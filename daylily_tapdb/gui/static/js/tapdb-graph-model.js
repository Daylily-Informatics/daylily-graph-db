/** Pure operations on one authorized DAG v2 or federation v1 response. */
(() => {
    'use strict';

    function text(value, field) {
        if (typeof value !== 'string' || !value.trim()) {
            throw new TypeError('Missing graph ' + field);
        }
        return value;
    }

    const optional = value => typeof value === 'string' && value.length ? value : null;
    const projectionKinds = new Set([
        'external_reference', 'external_reference_unresolved', 'external_identifier'
    ]);

    // Only typed references and explicit federation projections carry a foreign ID.
    // A copied value in an ordinary node's properties never establishes identity.
    function nodeRecord(raw) {
        const id = text(raw?.id, 'node id');
        const opaque = raw.record_type === 'external_identifier';
        const unresolved = raw.record_type === 'unresolved_external_boundary';
        const projected = opaque || unresolved;
        const euid = projected ? null : text(raw.euid, 'node EUID');
        const owner = projected ? null : text(raw.service_id, 'node service');
        const name = optional(raw.display_label);
        let foreign = null;
        let issuer = null;
        if (!raw.traversal_boundary) {
            const ref = raw.category === 'reference' && raw.type === 'external_identifier';
            if (opaque || (ref && raw.subtype === 'opaque' && raw.version === '1.0')) {
                const fields = opaque ? raw : raw.properties;
                foreign = optional(fields?.value);
                issuer = optional(fields?.namespace);
            } else if (unresolved ||
                       (ref && raw.subtype === 'tapdb_object' && ['2.0', '3.0'].includes(raw.version))) {
                const fields = unresolved ? raw : raw.properties;
                foreign = optional(fields?.target_object_euid);
                issuer = optional(fields?.target_service_id);
            }
        }
        return {
            id, euid, owner, name: name && name !== euid ? name : '',
            created: projected ? null : optional(raw.created_dt),
            type: optional(raw.type) || '', subtype: optional(raw.subtype) || '',
            foreign, issuer, projected, referenceIds: [], raw,
            stopped: projected || Boolean(raw.traversal_boundary) || raw.expandable === false
        };
    }

    function normalize(snapshot) {
        const {nodes: rawNodes, edges: rawEdges} = snapshot?.elements || {};
        if (!Array.isArray(rawNodes) || !Array.isArray(rawEdges)) {
            throw new TypeError('Graph elements require nodes and edges arrays');
        }
        if (snapshot.meta?.contract != null &&
            !['dag:v2', 'tapdb.federation:v1'].includes(snapshot.meta.contract)) {
            throw new TypeError('Unsupported graph contract');
        }
        const byId = new Map(), parents = new Map(), children = new Map();
        function register(record) {
            if (record.raw.global_id != null && record.raw.global_id !== record.id) {
                throw new TypeError('Graph global id mismatch');
            }
            if (snapshot.meta?.contract === 'dag:v2' &&
                (record.id !== record.euid || (snapshot.meta.service_id != null &&
                    snapshot.meta.service_id !== record.owner))) {
                throw new TypeError('Local graph identity mismatch');
            }
            if (snapshot.meta?.contract === 'tapdb.federation:v1' && !record.projected &&
                record.id !== record.owner + '::' + record.euid) {
                throw new TypeError('Federated graph identity mismatch');
            }
            if (byId.has(record.id)) throw new TypeError('Duplicate graph element id');
            byId.set(record.id, record);
            return record;
        }
        const nodes = rawNodes.map(item => {
            const node = nodeRecord(item?.data);
            parents.set(node.id, []);
            children.set(node.id, []);
            return register(node);
        });
        const references = new Map();
        const edges = rawEdges.map(item => {
            const raw = item?.data;
            const id = text(raw?.id, 'edge id');
            const {source, target} = raw;
            if (!children.has(source) || !parents.has(target)) {
                throw new TypeError('Missing graph edge endpoint');
            }
            const from = byId.get(source), to = byId.get(target);
            const projected = projectionKinds.has(raw.edge_kind);
            const owner = projected ? from.owner : text(raw.service_id, 'edge service');
            if (!owner || (!projected && (owner !== from.owner || owner !== to.owner)) ||
                (raw.source_service_id != null && raw.source_service_id !== from.owner) ||
                (raw.target_service_id != null && raw.target_service_id !== to.owner)) {
                throw new TypeError('Graph edge owner mismatch');
            }
            if (projected && (
                (raw.edge_kind === 'external_reference' && (to.projected ||
                    (raw.target_object_euid != null && raw.target_object_euid !== to.euid))) ||
                (raw.edge_kind === 'external_reference_unresolved' &&
                    to.raw.record_type !== 'unresolved_external_boundary') ||
                (raw.edge_kind === 'external_identifier' && to.raw.record_type !== 'external_identifier')
            )) throw new TypeError('Graph projection target mismatch');
            const edge = register({
                id, source, target, owner, projected, raw,
                euid: projected ? null : text(raw.euid, 'lineage EUID'),
                type: text(raw.relationship_type, 'relationship type'),
                created: optional(projected ? raw.asserted_at : raw.presentation?.asserted_at),
                cross: projected || from.owner !== to.owner
            });
            parents.get(target).push(edge);
            children.get(source).push(edge);
            if (projected) {
                const euid = optional(raw.external_reference_euid) ||
                    (raw.edge_kind === 'external_identifier' && optional(to.raw.external_reference_euid));
                if (euid) {
                    edge.reference = {owner, euid};
                    if (!references.has(target)) references.set(target, new Map());
                    references.get(target).set(JSON.stringify([owner, euid]), {owner, euid});
                }
            }
            return edge;
        });
        for (const [id, refs] of references) byId.get(id).referenceIds = [...refs.values()];
        return {nodes, edges, byId, parents, children};
    }

    function waves(model, id, direction, visibleNodeIds, visibleEdgeIds) {
        if (direction !== 'children' && direction !== 'parents') {
            throw new TypeError('Trace direction must be parents or children');
        }
        if (!model.parents.has(id) || !visibleNodeIds.has(id)) return [];
        const result = [];
        const visited = new Set([id]);
        let frontier = [id];
        while (frontier.length) {
            const next = new Set(), edges = [];
            for (const current of frontier) {
                if (model.byId.get(current).stopped) continue;
                for (const edge of model[direction].get(current)) {
                    const neighbor = direction === 'children' ? edge.target : edge.source;
                    if (!visibleEdgeIds.has(edge.id) || !visibleNodeIds.has(neighbor) ||
                        visited.has(neighbor)) continue;
                    next.add(neighbor);
                    edges.push(edge.id);
                }
            }
            if (!next.size) break;
            // Mark the whole level together so converging paths retain every edge.
            frontier = [...next];
            for (const neighbor of frontier) visited.add(neighbor);
            result.push({nodes: frontier, edges});
        }
        return result;
    }

    // Do not let Date.parse guess the user's local zone, round up an impossible
    // calendar date, or collapse distinct database timestamps to a millisecond.
    function instant(value) {
        const parts = /^(\d{4}-\d\d-\d\d)T((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$/.exec(value);
        if (!parts) return null;
        const [, day, clock, fraction = '', zone] = parts;
        const date = Date.parse(day);
        // The ECMAScript date-time format specifies three fraction digits.
        const ms = fraction.slice(0, 3).padEnd(3, '0');
        const time = Date.parse(day + 'T' + clock + '.' + ms + zone);
        if (!Number.isFinite(time) || !Number.isFinite(date) ||
            new Date(date).toISOString().slice(0, 10) !== day) return null;
        const extra = fraction.slice(3);
        return extra ? time + Number('0.' + extra) : time;
    }

    function timeline(model) {
        const current = [], times = new Map();
        for (const items of [model.nodes, model.edges]) {
            for (const item of items) {
                const time = instant(item.created);
                if (time == null) current.push(item.id);
                else {
                    if (!times.has(time)) times.set(time, []);
                    times.get(time).push(item.id);
                }
            }
        }
        const events = [...times].sort(([a], [b]) => a - b).map(([time, ids]) => ({time, ids}));
        return {events, current};
    }

    const identity = (owner, euid) => JSON.stringify([owner, euid]);

    function warnings(snapshot, model) {
        const {meta = {}} = snapshot;
        const result = [], seen = new Set();
        const nodes = new Map(), edges = new Map();
        for (const node of model.nodes) {
            if (!node.projected) nodes.set(identity(node.owner, node.euid), node.id);
        }
        for (const edge of model.edges) {
            if (!edge.projected) edges.set(identity(edge.owner, edge.euid), edge.id);
        }

        // Owners can supply the same issue on a node and in the envelope.
        // Keep distinct omitted lineages distinct even when their reasons match.
        function add(issue, nodeId = null, edgeId = null) {
            const reason = optional(issue.message) || optional(issue.reason) ||
                optional(issue.code) || text(issue.status, 'warning reason');
            const key = JSON.stringify([nodeId, edgeId, issue.code || issue.reason || reason,
                issue.lineage_euid, nodeId ? null : issue.service_id, nodeId ? null : issue.euid]);
            if (seen.has(key)) return;
            seen.add(key);
            result.push({reason, nodeId, edgeId});
        }
        if (meta.partial) add({message: 'Partial graph'});
        if (meta.truncated) {
            const reason = optional(meta.truncation_reason);
            add({message: reason ? 'Graph truncated · ' + reason : 'Graph truncated'});
        }
        for (const {raw, owner, id} of model.nodes) {
            if (raw.traversal_boundary) add(raw.traversal_boundary, id);
            for (const issue of raw.graph_issues || []) {
                add(issue, id, edges.get(identity(owner, issue.lineage_euid)));
            }
            if (raw.record_type === 'unresolved_external_boundary') {
                // A bridge is a projection. Anchor the warning at the disclosed
                // local reference when present, otherwise at the visible source.
                const bridges = model.parents.get(id);
                if (!bridges.length) add(raw, id);
                for (const bridge of bridges) {
                    const ref = nodes.get(identity(bridge.owner, bridge.raw.external_reference_euid));
                    const edge = edges.get(identity(bridge.owner, bridge.raw.lineage_euid));
                    add(raw, ref || bridge.source, edge || bridge.id);
                }
            }
        }
        for (const issue of snapshot.warnings || []) {
            if (typeof issue === 'string') {
                add({message: issue});
                continue;
            }
            const owner = issue.service_id ?? meta.service_id;
            const nodeId = model.parents.has(issue.source) ? issue.source :
                nodes.get(identity(owner, issue.euid));
            const edgeOwner = nodeId ? model.byId.get(nodeId).owner : owner;
            add(issue, nodeId, edges.get(identity(edgeOwner, issue.lineage_euid)));
        }
        return result;
    }

    const labelNames = ['euid', 'name', 'created', 'type', 'subtype'];
    const choices = new Map([
        ['arrow_direction', ['parent_to_child', 'child_to_parent']],
        ['edge_color', ['relationship', 'owner']],
        ['layout', ['dagre', 'timeline', 'service', 'preset']]
    ]);

    function settings({organization, host, saved, local} = {}) {
        const result = {
            arrow_direction: 'parent_to_child', edge_color: 'relationship',
            layout: 'dagre', labels: [...labelNames]
        };
        const unsupported = new Set();
        for (const source of [organization, host, saved, local]) {
            if (source == null) continue;
            if (Object.hasOwn(source, 'contract') && source.contract !== 'tapdb.dag-view-definition/v2') {
                unsupported.add('contract');
                continue;
            }
            for (const [key, value] of Object.entries(source)) {
                if (key === 'contract' || (key === 'time_order' && value === 'older_left')) continue;
                if (key === 'labels' && Array.isArray(value)) {
                    const labels = value.filter(label => labelNames.includes(label));
                    if (labels.length !== value.length) unsupported.add(key);
                    if (labels.length || !value.length) result.labels = [...new Set(labels)];
                } else if (choices.get(key)?.includes(value)) {
                    result[key] = value;
                } else {
                    unsupported.add(key);
                }
            }
        }
        return {...result, unsupported: [...unsupported]};
    }

    // Match only identical visible fan-outs in one ownership, tenancy and
    // relationship scope. Never build a source x target product or discard
    // parallel lineages. Every visible edge belongs to at most one group.
    function groups(model, visibleEdgeIds) {
        const buckets = new Map();
        for (const {id: source, raw, owner} of model.nodes) {
            const fanouts = new Map();
            for (const edge of model.children.get(source)) {
                if (!visibleEdgeIds.has(edge.id)) continue;
                const target = model.byId.get(edge.target);
                const scope = JSON.stringify([edge.owner, edge.type, edge.raw.edge_kind,
                    owner, raw.tenant_id, target.owner, target.raw.tenant_id,
                    target.projected ? target.issuer : null]);
                if (!fanouts.has(scope)) fanouts.set(scope, {targets: new Set(), edges: []});
                const fan = fanouts.get(scope);
                fan.targets.add(edge.target);
                fan.edges.push(edge.id);
            }
            for (const [scope, fan] of fanouts) {
                const targets = [...fan.targets].sort();
                let key = 'group:' + JSON.stringify([scope, targets]);
                while (model.byId.has(key)) key = 'group:' + key;
                if (!buckets.has(key)) {
                    const {owner, type} = model.byId.get(fan.edges[0]);
                    buckets.set(key, {key, owner, type, edges: [], sources: [], targets});
                }
                const group = buckets.get(key);
                group.sources.push(source);
                for (const id of fan.edges) group.edges.push(id);
            }
        }
        return [...buckets.values()].filter(group => group.edges.length > 1);
    }

    globalThis.TapDBGraphModel = Object.freeze({normalize, waves, timeline, warnings, settings, groups});
})();
