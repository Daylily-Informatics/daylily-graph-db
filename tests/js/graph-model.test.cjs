'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
require('../../daylily_tapdb/gui/static/js/tapdb-graph-model.js');
const {normalize, waves, timeline, warnings, settings, groups} = globalThis.TapDBGraphModel;

// These are opaque fixture labels, never links to a service.
const node = (id, fields = {}) => ({
    data: {id, euid: id, service_id: 'local', display_label: id, ...fields}
});
const edge = (id, source, target, fields = {}) => ({
    data: {id, euid: id, service_id: 'local', source, target, relationship_type: 'contains', ...fields}
});
const graph = (nodes, edges = [], meta = {}) => ({
    elements: {nodes, edges}, meta: {contract: 'dag:v2', service_id: 'local', ...meta}
});
const federated = (nodes, edges) => ({
    elements: {nodes, edges}, meta: {contract: 'tapdb.federation:v1'}
});
const ids = records => new Set(records.map(record => record.id));

test('ordinary records cannot manufacture foreign references or links from properties', () => {
    const properties = {target_object_euid: 'Mixed/Case.000', target_service_id: 'issuer'};
    const coordinates = {category: 'reference', type: 'external_identifier'};
    const model = normalize(graph([
        node('plain', {properties}),
        node('first', {...coordinates, subtype: 'tapdb_object', version: '3.0', properties}),
        node('second', {...coordinates, subtype: 'opaque', version: '1.0',
            properties: {value: '0000.aB/1', namespace: 'provider'}, display_label: 'Aliquot'}),
        node('stopped', {...coordinates, subtype: 'tapdb_object', version: '2.0', properties,
            traversal_boundary: {code: 'invalid_external_reference'}})
    ]));
    assert.equal(model.byId.get('plain').name, '');
    assert.equal(model.byId.get('plain').foreign, null);
    assert.equal(model.byId.get('first').foreign, 'Mixed/Case.000');
    assert.equal(model.byId.get('first').issuer, 'issuer');
    assert.equal(model.byId.get('second').name, 'Aliquot');
    assert.equal(model.byId.get('second').foreign, '0000.aB/1');
    assert.equal(model.byId.get('second').issuer, 'provider');
    assert.equal(model.byId.get('stopped').foreign, null);
    assert.equal(model.edges.length, 0);
});

test('rejects malformed identities and missing endpoints instead of repairing the graph', () => {
    assert.throws(() => normalize({elements: {nodes: []}}), /arrays/);
    assert.throws(() => normalize(graph([], [], {contract: 'unknown'})), /contract/);
    assert.throws(() => normalize(graph([node('root'), node('root')])), /Duplicate/);
    assert.throws(() => normalize(graph([node('root', {service_id: 'other'})])), /identity mismatch/);
    assert.throws(() => normalize(graph([node('root', {euid: 'other'})])), /identity mismatch/);
    assert.throws(() => normalize(federated([node('root')], [])), /identity mismatch/);
    const nodes = [node('root'), node('leaf')];
    assert.throws(() => normalize(graph(nodes, [edge('leaf', 'root', 'leaf')])), /Duplicate/);
    assert.throws(() => normalize(graph(nodes, [edge('one', 'root', 'absent')])), /endpoint/);
    assert.throws(() => normalize(graph(nodes, [edge('one', 'root', 'leaf', {service_id: 'other'})])),
        /owner mismatch/);
    assert.throws(() => normalize(federated([node('root', {global_id: 'other::root'})], [])),
        /global id mismatch/);
});

test('distance waves include every shortest path and parallel edge, respecting filters and stops', () => {
    const model = normalize(graph([
        node('root'), node('left'), node('right'), node('shared'),
        node('stop', {traversal_boundary: {code: 'unsupported_external_reference'}}), node('hidden')
    ], [
        edge('first', 'root', 'left'), edge('second', 'root', 'right'),
        edge('third', 'left', 'shared'), edge('fourth', 'right', 'shared'),
        edge('parallel', 'left', 'shared'), edge('back', 'shared', 'root'),
        edge('end', 'shared', 'stop'), edge('beyond', 'stop', 'hidden')
    ]));
    const visible = ids(model.nodes), links = ids(model.edges);
    assert.deepEqual(waves(model, 'root', 'children', visible, links), [
        {nodes: ['left', 'right'], edges: ['first', 'second']},
        {nodes: ['shared'], edges: ['third', 'parallel', 'fourth']},
        {nodes: ['stop'], edges: ['end']}
    ]);
    assert.deepEqual(waves(model, 'shared', 'parents', visible, links), [
        {nodes: ['left', 'right'], edges: ['third', 'fourth', 'parallel']},
        {nodes: ['root'], edges: ['first', 'second']}
    ]);
    visible.delete('left');
    links.delete('fourth');
    assert.deepEqual(waves(model, 'root', 'children', visible, links),
        [{nodes: ['right'], edges: ['second']}]);
    assert.deepEqual(waves(model, 'left', 'children', visible, links), []);
    assert.throws(() => waves(model, 'root', 'arrows', visible, links), /direction/);
});

test('creation and assertion events are independent, zoned and include singleton records', () => {
    const model = normalize(graph([
        node('root', {created_dt: '2026-03-01T00:00:00.000000Z'}),
        node('sample', {created_dt: '2026-02-28T16:00:00-08:00'}),
        node('singleton', {created_dt: '2026-03-01T00:00:00.000001Z'}),
        node('undated'), node('local time', {created_dt: '2026-03-01T00:00:40'}),
        node('invalid', {created_dt: '2026-02-30T00:00:00Z'})
    ], [
        edge('later', 'root', 'sample', {presentation: {asserted_at: '2026-03-01T00:00:07.4Z'}}),
        edge('current', 'root', 'sample', {created_dt: '2026-03-01T00:00:08Z'})
    ]));
    const {events, current} = timeline(model);
    assert.deepEqual(events.map(event => event.ids), [['root', 'sample'], ['singleton'], ['later']]);
    assert.ok(events[0].time < events[1].time);
    assert.equal(events[2].time - events[0].time, 7400);
    assert.deepEqual(current, ['undated', 'local time', 'invalid', 'current']);
});

test('owner-qualified warnings locate the correct boundary and deduplicate mirrored issues', () => {
    const problem = {code: 'unavailable_endpoint', message: 'Endpoint unavailable', lineage_euid: 'link'};
    const boundary = {code: 'invalid_node_contract', message: 'Invalid node'};
    const snapshot = federated([
        node('first::record', {service_id: 'first', euid: 'record', graph_issues: [problem]}),
        node('second::record', {service_id: 'second', euid: 'record', traversal_boundary: boundary})
    ], []);
    snapshot.warnings = [
        {service_id: 'first', euid: 'record', ...problem},
        {service_id: 'second', euid: 'record', reason: boundary.code, message: 'record: Invalid node'},
        {service_id: 'other', euid: 'record', message: 'Unlocated'}
    ];
    assert.deepEqual(warnings(snapshot, normalize(snapshot)), [
        {reason: 'Endpoint unavailable', nodeId: 'first::record', edgeId: null},
        {reason: 'Invalid node', nodeId: 'second::record', edgeId: null},
        {reason: 'Unlocated', nodeId: null, edgeId: null}
    ]);
    const empty = graph([], [], {partial: true, truncated: true, truncation_reason: 'max_nodes'});
    const summaries = warnings(empty, normalize(empty));
    assert.equal(summaries.length, 2);
    assert.match(summaries[1].reason, /max_nodes/);
    assert.ok(summaries.every(item => item.nodeId === null && item.edgeId === null));
});

test('federated bridges are display projections, keeping the actual lineage and local reference', () => {
    const snapshot = federated([
        node('left::source', {euid: 'source', service_id: 'left'}),
        node('left::reference', {euid: 'reference', service_id: 'left'}),
        node('right::source', {euid: 'source', service_id: 'right'}),
        {data: {id: 'opaque', record_type: 'external_identifier', value: '000.domain',
            namespace: 'provider', external_reference_euid: 'identifier', expandable: false}},
        {data: {id: 'boundary', record_type: 'unresolved_external_boundary',
            target_service_id: 'missing', target_object_euid: 'sample', reason: 'deadline'}}
    ], [
        edge('left::local', 'left::source', 'left::reference', {service_id: 'left', euid: 'local'}),
        {data: {id: 'bridge', source: 'left::source', target: 'right::source',
            edge_kind: 'external_reference', source_service_id: 'left', target_service_id: 'right',
            target_object_euid: 'source', relationship_type: 'uses', external_reference_euid: 'local ref',
            lineage_euid: 'uses source', asserted_at: '2026-03-01T00:00:00Z'}},
        {data: {id: 'lookup', source: 'left::source', target: 'opaque',
            edge_kind: 'external_identifier', lineage_euid: 'foreign', relationship_type: 'identifier'}},
        {data: {id: 'failed', source: 'left::source', target: 'boundary',
            edge_kind: 'external_reference_unresolved', external_reference_euid: 'reference',
            lineage_euid: 'local', relationship_type: 'contains'}}
    ]);
    const model = normalize(snapshot);
    assert.equal(model.byId.get('bridge').owner, 'left');
    assert.equal(model.byId.get('bridge').euid, null);
    assert.equal(model.byId.get('bridge').cross, true);
    assert.equal(model.byId.get('right::source').owner, 'right');
    assert.deepEqual(model.byId.get('right::source').referenceIds, [{owner: 'left', euid: 'local ref'}]);
    assert.equal(model.byId.get('opaque').euid, null);
    assert.equal(model.byId.get('opaque').foreign, '000.domain');
    assert.deepEqual(model.byId.get('opaque').referenceIds, [{owner: 'left', euid: 'identifier'}]);
    assert.deepEqual(model.byId.get('boundary').referenceIds, [{owner: 'left', euid: 'reference'}]);
    assert.deepEqual(warnings(snapshot, model), [
        {reason: 'deadline', nodeId: 'left::reference', edgeId: 'left::local'}
    ]);
    assert.deepEqual(timeline(model).events[0].ids, ['bridge']);
    snapshot.elements.edges[1].data.target_service_id = 'left';
    assert.throws(() => normalize(snapshot), /owner mismatch/);
});

test('settings are display-only and reopening resets local overrides without touching the saved view', () => {
    const organization = {edge_color: 'owner', layout: 'service'};
    const host = {layout: 'dagre'};
    const saved = Object.freeze({
        contract: 'tapdb.dag-view-definition/v2', layout: 'timeline', time_order: 'older_left',
        arrow_direction: 'child_to_parent', labels: Object.freeze(['euid', 'type']),
        visibility: {hidden_edges: []}, editing: true
    });
    const local = {edge_color: 'relationship', arrow_direction: 'parent_to_child'};
    assert.equal(settings({organization, host}).layout, 'dagre');
    const adjusted = settings({organization, host, saved, local});
    assert.deepEqual(adjusted, {
        edge_color: 'relationship', arrow_direction: 'parent_to_child', layout: 'timeline',
        labels: ['euid', 'type'], unsupported: ['visibility', 'editing']
    });
    adjusted.labels.push('name');
    const reopened = settings({organization, host, saved});
    assert.equal(reopened.arrow_direction, 'child_to_parent');
    assert.equal(reopened.edge_color, 'owner');
    assert.deepEqual(reopened.labels, ['euid', 'type']);
    assert.deepEqual(settings({saved: {contract: 'unknown', layout: 'service'}}).unsupported, ['contract']);
    assert.deepEqual(settings({local: {layout: 'unknown', labels: ['invalid'], edge_color: 'invalid'}})
        .unsupported, ['layout', 'labels', 'edge_color']);
});

test('groups retain the exact visible membership of a dense repeated fan-out', () => {
    const sources = Array.from({length: 494}, (_, index) => 'source ' + index);
    const targets = Array.from({length: 33}, (_, index) => 'pool ' + index);
    const nodes = [...sources, ...targets].map(name => node(name));
    const links = sources.flatMap(source =>
        targets.map(target => edge(source + '/' + target, source, target)));
    links.push(edge('parallel', sources[0], targets[0]));
    const model = normalize(graph(nodes, links));
    const visible = ids(model.edges);
    const dense = groups(model, visible);
    assert.equal(dense.length, 1);
    assert.equal(dense[0].edges.length, 494 * 33 + 1);
    assert.equal(new Set(dense[0].edges).size, visible.size);
    assert.deepEqual(dense[0].sources, sources);
    assert.deepEqual(new Set(dense[0].targets), new Set(targets));
    visible.delete(links[1].data.id);
    const split = groups(model, visible);
    assert.equal(split.length, 2);
    assert.equal(new Set(split.map(group => group.key)).size, 2);
    assert.ok(split.every(group => !model.byId.has(group.key)));
    assert.deepEqual(new Set(split.flatMap(group => group.edges)), visible);
});

test('fan-in groups stay within tenant and relationship boundaries and omit singletons', () => {
    const model = normalize(graph([
        node('first', {tenant_id: 'one'}), node('second', {tenant_id: 'one'}),
        node('third', {tenant_id: 'two'}), node('shared')
    ], [
        edge('first link', 'first', 'shared'), edge('second link', 'second', 'shared'),
        edge('third link', 'third', 'shared'), edge('other', 'second', 'shared', {relationship_type: 'uses'})
    ]));
    const result = groups(model, ids(model.edges));
    assert.equal(result.length, 1);
    assert.deepEqual(result[0].edges, ['first link', 'second link']);
    assert.deepEqual(result[0].targets, ['shared']);
});
