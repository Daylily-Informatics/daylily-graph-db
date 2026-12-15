/**
 * TapDB canonical DAG-v2 graph explorer.
 */

const TAPDB_BASE_PATH =
    typeof window !== 'undefined' && window.TAPDB_BASE_PATH
        ? String(window.TAPDB_BASE_PATH).replace(/\/+$/, '')
        : '';
const CAN_MUTATE = Boolean(
    typeof window !== 'undefined' && window.TAPDB_GRAPH_CAN_MUTATE
);

function tapdbUrl(path) {
    const normalized = (path || '').startsWith('/') ? path : `/${path}`;
    return `${TAPDB_BASE_PATH}${normalized}`;
}

let cy = null;
window.cy = null;
let keyboardHandlersInstalled = false;
let controlsBound = false;
let pendingLineageChildId = null;
let neighborhoodAnchorId = null;
let neighborhoodDepth = 1;
let currentGraphMeta = {};
let graphSnapshot = null;
let browserView = null;
let detailRequest = 0;
let graphRequest = 0;
let loadedQuery = null;
const tapTracker = new Map();
const STORAGE_KEY = 'tapdb_graph_controls_v2';
const keyState = {
    d: false,
    l: false,
    n: false,
};
const DEFAULT_CONTROL_STATE = {
    layout: 'dagre',
    edgeThreshold: 1,
    distance: 0,
    searchQuery: '',
    hiddenTypes: {},
    mutedSubtypes: {},
};
let controlState = {
    ...DEFAULT_CONTROL_STATE,
    hiddenTypes: {},
    mutedSubtypes: {},
};

const TAP_SEQUENCE_MS = 700;
const WAVE_STEP_MS = 260;
const WAVE_GLOW_MS = 520;

const cytoscapeStyle = [
    {
        selector: 'node',
        style: {
            'background-color': 'data(color)',
            'label': 'data(id)',  // Show EUID as label
            'color': '#fff',
            'text-valign': 'bottom',
            'text-halign': 'center',
            'font-size': '11px',
            'font-weight': 'bold',
            'text-margin-y': '5px',
            'width': '40px',
            'height': '40px',
            'border-width': '2px',
            'border-color': '#333',
            'text-outline-color': '#000',
            'text-outline-width': '2px',
            'shadow-color': '#000',
            'shadow-opacity': 0.25,
            'shadow-blur': 4,
            'transition-property': 'background-color, border-color, border-width, shadow-color, shadow-opacity, shadow-blur, opacity',
            'transition-duration': '420ms',
            'opacity': 1,
        }
    },
    {
        selector: 'node[boundary_label]',
        style: {
            'label': 'data(boundary_label)',
            'background-color': '#53606b',
            'border-color': '#e8ba6c',
            'border-style': 'dashed',
            'text-wrap': 'wrap',
        }
    },
    {
        selector: 'node:selected',
        style: {
            'border-width': '4px',
            'border-color': '#fff',
            'background-color': '#e74c3c',
        }
    },
    {
        selector: 'node.link-anchor',
        style: {
            'border-color': '#ffe47a',
            'border-width': '5px',
            'shadow-color': '#ffe47a',
            'shadow-opacity': 0.95,
            'shadow-blur': 22,
        }
    },
    {
        selector: 'node.wave-child',
        style: {
            'background-color': '#ff4fa3',
            'border-color': '#ffd7ea',
            'border-width': '5px',
            'shadow-color': '#ff4fa3',
            'shadow-opacity': 0.9,
            'shadow-blur': 26,
        }
    },
    {
        selector: 'node.wave-parent',
        style: {
            'background-color': '#26d9ff',
            'border-color': '#cbf7ff',
            'border-width': '5px',
            'shadow-color': '#26d9ff',
            'shadow-opacity': 0.9,
            'shadow-blur': 26,
        }
    },
    {
        selector: 'node.neighborhood-glow',
        style: {
            'border-color': '#f7c948',
            'border-width': '5px',
            'shadow-color': '#f7c948',
            'shadow-opacity': 0.9,
            'shadow-blur': 20,
        }
    },
    {
        selector: 'node.search-match',
        style: {
            'border-color': '#8be9fd',
            'border-width': '5px',
            'shadow-color': '#8be9fd',
            'shadow-opacity': 0.8,
            'shadow-blur': 16,
        }
    },
    {
        selector: 'node.transparent, edge.transparent',
        style: {
            'opacity': 0.14,
        }
    },
    {
        selector: 'node.subtype-muted, edge.subtype-muted',
        style: {
            'opacity': 0.24,
        }
    },
    {
        selector: 'edge',
        style: {
            // Directed edges: always render arrowhead on the *target* end.
            // Extra endpoint/distance settings keep arrowheads visible outside node borders.
            'width': 2,
            'line-color': '#666',
            'curve-style': 'bezier',
            'source-arrow-shape': 'none',
            'target-arrow-shape': 'triangle',
            'target-arrow-fill': 'filled',
            'target-arrow-color': '#666',
            'source-endpoint': 'outside-to-node',
            'target-endpoint': 'outside-to-node',
            'target-distance-from-node': 6,
            'arrow-scale': 1.6,
            'opacity': 1,
        }
    },
    {
        selector: 'edge:selected',
        style: {
            'line-color': '#e74c3c',
            'target-arrow-color': '#e74c3c',
            'width': 3,
        }
    }
];

function setStatus(message, level = '') {
    const el = document.getElementById('graph-mode-status');
    if (!el) {
        return;
    }
    el.textContent = message;
    el.className = '';
    if (level) {
        el.classList.add(level);
    }
}

function getNodeType(node) {
    return node.data('type') || node.data('obj_type') || 'unknown';
}

function getNodeSubtype(node) {
    return node.data('subtype') || 'unknown';
}

function colorForCategory(value) {
    const palette = [
        '#2563eb', '#7c3aed', '#0891b2', '#059669', '#ca8a04',
        '#dc2626', '#db2777', '#4f46e5', '#0f766e', '#9333ea',
    ];
    const text = String(value || 'unknown');
    let hash = 0;
    for (let index = 0; index < text.length; index += 1) {
        hash = ((hash * 31) + text.charCodeAt(index)) >>> 0;
    }
    return palette[hash % palette.length];
}

function loadPersistedControls() {
    try {
        const raw = window.localStorage.getItem(STORAGE_KEY);
        if (!raw) {
            return;
        }
        const parsed = JSON.parse(raw);
        controlState = {
            ...DEFAULT_CONTROL_STATE,
            ...parsed,
            hiddenTypes: { ...(parsed.hiddenTypes || {}) },
            mutedSubtypes: { ...(parsed.mutedSubtypes || {}) },
        };
    } catch (_err) {
        controlState = {
            ...DEFAULT_CONTROL_STATE,
            hiddenTypes: {},
            mutedSubtypes: {},
        };
    }
}

function persistControls() {
    try {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(controlState));
    } catch (_err) {
        // Best effort only.
    }
}

function applyControlStateToUI() {
    const layoutEl = document.getElementById('layout-select');
    const transparencyEl = document.getElementById('transparency-slider');
    const distanceEl = document.getElementById('distance-slider');
    const searchEl = document.getElementById('search-query');
    const transparencyDisplay = document.getElementById('transparency-display');
    const distanceDisplay = document.getElementById('distance-display');

    if (layoutEl) {
        layoutEl.value = controlState.layout || DEFAULT_CONTROL_STATE.layout;
    }
    if (transparencyEl) {
        transparencyEl.value = String(controlState.edgeThreshold ?? DEFAULT_CONTROL_STATE.edgeThreshold);
    }
    if (distanceEl) {
        distanceEl.value = String(controlState.distance ?? DEFAULT_CONTROL_STATE.distance);
    }
    if (searchEl) {
        searchEl.value = controlState.searchQuery || '';
    }
    if (transparencyDisplay) {
        transparencyDisplay.textContent = String(controlState.edgeThreshold ?? DEFAULT_CONTROL_STATE.edgeThreshold);
    }
    if (distanceDisplay) {
        distanceDisplay.textContent = String(controlState.distance ?? DEFAULT_CONTROL_STATE.distance);
    }
}

function syncControlStateFromUI() {
    const layoutEl = document.getElementById('layout-select');
    const transparencyEl = document.getElementById('transparency-slider');
    const distanceEl = document.getElementById('distance-slider');
    const searchEl = document.getElementById('search-query');

    if (layoutEl) {
        controlState.layout = layoutEl.value || DEFAULT_CONTROL_STATE.layout;
    }
    if (transparencyEl) {
        controlState.edgeThreshold = Number.parseInt(transparencyEl.value, 10) || 0;
    }
    if (distanceEl) {
        controlState.distance = Number.parseInt(distanceEl.value, 10) || 0;
    }
    if (searchEl) {
        controlState.searchQuery = searchEl.value || '';
    }
}

function bindControlEvents() {
    if (controlsBound) {
        return;
    }
    controlsBound = true;

    const transparencyEl = document.getElementById('transparency-slider');
    const distanceEl = document.getElementById('distance-slider');
    const searchEl = document.getElementById('search-query');
    const findEl = document.getElementById('find-euid');
    const startEl = document.getElementById('start-euid');
    const depthEl = document.getElementById('depth');
    const maxNodesEl = document.getElementById('max-nodes');
    const maxEdgesEl = document.getElementById('max-edges');
    const saveBtn = document.getElementById('graph-save');

    if (transparencyEl) {
        transparencyEl.addEventListener('input', () => {
            syncControlStateFromUI();
            applyFiltersAndStyles({ centerSearch: false });
            persistControls();
        });
    }

    if (distanceEl) {
        distanceEl.addEventListener('input', () => {
            syncControlStateFromUI();
            applyFiltersAndStyles({ centerSearch: false });
            persistControls();
        });
    }

    if (searchEl) {
        searchEl.addEventListener('input', () => {
            syncControlStateFromUI();
            applySearch(false);
            persistControls();
        });
        searchEl.addEventListener('keydown', (evt) => {
            if (evt.key === 'Enter') {
                evt.preventDefault();
                applySearch(true);
            }
        });
    }

    if (findEl) {
        findEl.addEventListener('keydown', (evt) => {
            if (evt.key === 'Enter') {
                evt.preventDefault();
                findAndCenterByEuid();
            }
        });
    }

    [startEl, depthEl, maxNodesEl, maxEdgesEl].forEach((input) => {
        if (!input) {
            return;
        }
        input.addEventListener('keydown', (evt) => {
            if (evt.key !== 'Enter') {
                return;
            }
            evt.preventDefault();
            void loadGraph();
        });
    });

    if (saveBtn) {
        saveBtn.addEventListener('click', saveDag);
    }
}

function installKeyboardHandlers() {
    if (keyboardHandlersInstalled) {
        return;
    }
    keyboardHandlersInstalled = true;

    document.addEventListener('keydown', (evt) => {
        if (browserView || evt.target.closest?.('input, textarea, select, [contenteditable]')) return;
        const key = (evt.key || '').toLowerCase();
        if (key === 'd' && CAN_MUTATE) {
            keyState.d = true;
        }
        if (key === 'l' && CAN_MUTATE) {
            keyState.l = true;
            if (!pendingLineageChildId) {
                setStatus('Link mode: hold L and click a child node.', 'warn');
            }
        }
        if (key === 'n') {
            keyState.n = true;
        }
        if (key === 'escape') {
            clearPendingLineageSelection();
            setStatus('Cleared selection.', 'warn');
        }
    });

    document.addEventListener('keyup', (evt) => {
        const key = (evt.key || '').toLowerCase();
        if (key === 'd') {
            keyState.d = false;
        }
        if (key === 'l') {
            keyState.l = false;
        }
        if (key === 'n') {
            keyState.n = false;
        }
    });
}

function registerTapSequence(nodeId, button) {
    const key = `${nodeId}|${button}`;
    const now = Date.now();
    const prev = tapTracker.get(key);

    let count = 1;
    if (prev && now - prev.lastTs <= TAP_SEQUENCE_MS) {
        count = prev.count + 1;
    }

    tapTracker.set(key, { count, lastTs: now });

    if (count >= 3) {
        tapTracker.set(key, { count: 0, lastTs: now });
        return true;
    }
    return false;
}

function clearPendingLineageSelection() {
    if (!pendingLineageChildId || !cy) {
        pendingLineageChildId = null;
        return;
    }
    const node = cy.getElementById(pendingLineageChildId);
    if (node && node.length > 0) {
        node.removeClass('link-anchor');
    }
    pendingLineageChildId = null;
}

function setPendingLineageChild(node) {
    clearPendingLineageSelection();
    pendingLineageChildId = node.id();
    node.addClass('link-anchor');
    setStatus(`Link mode: child ${pendingLineageChildId} selected. Click parent node.`, 'warn');
}

function collectWaveLevels(startNode, direction) {
    const levels = [];
    const visited = new Set([startNode.id()]);
    let frontier = cy.collection(startNode);

    while (frontier.length > 0) {
        let next = cy.collection();

        frontier.forEach((node) => {
            if (!node.visible() || node.data('traversal_boundary')) return;
            const neighbors = direction === 'children'
                ? node.outgoers('edge:visible').targets(':visible')
                : node.incomers('edge:visible').sources(':visible');

            neighbors.forEach((neighbor) => {
                const nid = neighbor.id();
                if (!visited.has(nid)) {
                    visited.add(nid);
                    next = next.add(neighbor);
                }
            });
        });

        if (next.length === 0) {
            break;
        }

        levels.push(next);
        frontier = next;
    }

    return levels;
}

function runWaveFromNode(startNode, direction) {
    if (!cy || !startNode) {
        return;
    }

    const levels = collectWaveLevels(startNode, direction);
    if (levels.length === 0) {
        setStatus(`No ${direction} found for ${startNode.id()}.`, 'warn');
        return;
    }

    const className = direction === 'children' ? 'wave-child' : 'wave-parent';
    const colorName = direction === 'children' ? 'pink' : 'aqua';
    setStatus(`Running ${direction} wave (${colorName}) from ${startNode.id()}...`, 'ok');

    levels.forEach((nodes, index) => {
        window.setTimeout(() => {
            nodes.addClass(className);
            window.setTimeout(() => {
                nodes.removeClass(className);
            }, WAVE_GLOW_MS);
        }, index * WAVE_STEP_MS);
    });
}

function runNeighborhoodFromNode(node) {
    if (!cy || !node) {
        return;
    }

    if (neighborhoodAnchorId === node.id()) {
        neighborhoodDepth += 1;
    } else {
        neighborhoodAnchorId = node.id();
        neighborhoodDepth = 1;
    }

    let neighborhood = node.closedNeighborhood();
    for (let i = 1; i < neighborhoodDepth; i += 1) {
        neighborhood = neighborhood.union(neighborhood.closedNeighborhood());
    }

    const nodeOnly = neighborhood.nodes();
    nodeOnly.addClass('neighborhood-glow');
    window.setTimeout(() => {
        nodeOnly.removeClass('neighborhood-glow');
    }, 900);

    setStatus(`Neighborhood depth ${neighborhoodDepth} from ${node.id()}.`, 'ok');
}

function displayedRevision(ele) {
    const revision = ele.data('record_revision');
    if (!Number.isSafeInteger(revision) || revision < 0) {
        throw new Error('Missing or invalid record revision. Reload the graph and review the selection.');
    }
    return revision;
}

function mutationFailure(response, payload) {
    const message = payload.detail || payload.message || `HTTP ${response.status}`;
    return new Error(response.status === 409
        ? `${message}. Reload the graph and review changes before trying again.`
        : message);
}

async function deleteGraphObject(ele) {
    const objectId = ele.data('id');
    const typeLabel = ele.isNode() ? 'node' : 'edge';
    if (!CAN_MUTATE) {
        setStatus(`Administrator access is required to delete a ${typeLabel}.`, 'warn');
        return;
    }
    if (!window.confirm(`Soft-delete ${typeLabel} ${objectId}?`)) {
        setStatus(`Delete cancelled for ${typeLabel} ${objectId}.`, 'warn');
        return;
    }

    try {
        const expected = displayedRevision(ele);
        const response = await fetch(tapdbUrl(`/api/objects/${encodeURIComponent(objectId)}?apply=true&expected_revision=${expected}`), {
            method: 'DELETE',
            headers: {
                'Accept': 'application/json',
            },
        });

        let payload = {};
        try {
            payload = await response.json();
        } catch (_err) {
            // Non-JSON responses still handled by HTTP status.
        }

        if (!response.ok) {
            throw mutationFailure(response, payload);
        }

        if (ele.cy() !== cy) return;
        // Remove clicked element locally for immediate feedback.
        if (ele && ele.length > 0) {
            ele.remove();
        }

        invalidateSnapshot();
        refreshLegendFromCurrentGraph();
        applyFiltersAndStyles({ centerSearch: false });
        renderMermaidSource();
        setStatus(`Deleted ${typeLabel} ${objectId}.`, 'ok');
    } catch (error) {
        console.error('Delete failed:', error);
        setStatus(`Delete failed: ${error.message}`, 'error');
    }
}

function pickRelationshipType(childId, parentId) {
    const dialog = document.getElementById('relationship-dialog');
    const selectEl = document.getElementById('relationship-type-select');
    const contextEl = document.getElementById('relationship-dialog-context');
    const cancelBtn = document.getElementById('relationship-dialog-cancel');
    const createBtn = document.getElementById('relationship-dialog-create');

    if (!dialog || !selectEl || !cancelBtn || !createBtn || typeof dialog.showModal !== 'function') {
        setStatus('The relationship confirmation dialog is unavailable.', 'error');
        return Promise.resolve(null);
    }

    contextEl.textContent = `Parent: ${parentId} -> Child: ${childId}`;
    selectEl.value = 'generic';

    return new Promise((resolve) => {
        const cleanup = () => {
            cancelBtn.removeEventListener('click', onCancel);
            createBtn.removeEventListener('click', onCreate);
            dialog.removeEventListener('cancel', onCancel);
        };

        const onCancel = () => {
            cleanup();
            dialog.close();
            resolve(null);
        };

        const onCreate = () => {
            const value = (selectEl.value || '').trim();
            cleanup();
            dialog.close();
            resolve(value || null);
        };

        cancelBtn.addEventListener('click', onCancel);
        createBtn.addEventListener('click', onCreate);
        dialog.addEventListener('cancel', onCancel);
        dialog.showModal();
    });
}

async function createLineageEdge(child, parent, relationshipType) {
    const childId = child.id();
    const parentId = parent.id();
    if (!CAN_MUTATE) {
        throw new Error('Administrator access is required to create lineage');
    }
    if (child.cy() !== cy || parent.cy() !== cy || child.removed() || parent.removed()) {
        throw new Error('The graph changed. Select both endpoints again.');
    }
    const response = await fetch(tapdbUrl(`/api/object/${encodeURIComponent(childId)}/lineage`), {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
        body: JSON.stringify({
            related_euid: parentId,
            expected_revision: displayedRevision(child),
            related_expected_revision: displayedRevision(parent),
            direction: 'parent',
            relationship_type: relationshipType,
        }),
    });

    let payload = {};
    try {
        payload = await response.json();
    } catch (_err) {
        // Non-JSON responses still handled by HTTP status.
    }

    if (!response.ok) {
        throw mutationFailure(response, payload);
    }

    const edgeId = String(payload.lineage_euid || '');
    if (!edgeId) {
        throw new Error('TapDB did not return a persisted lineage EUID');
    }
    if (child.cy() !== cy) return;
    invalidateSnapshot();
    cy.add({
        group: 'edges',
        data: {
            id: edgeId,
            euid: edgeId,
            record_revision: payload.record_revision,
            source: parentId,
            target: childId,
            relationship_type: relationshipType,
        },
    });

    refreshLegendFromCurrentGraph();
    applyFiltersAndStyles({ centerSearch: false });
    renderMermaidSource();
    setStatus(`Created edge ${parentId} -> ${childId} (${relationshipType}).`, 'ok');
}

function refreshLegendFromCurrentGraph() {
    if (!cy) {
        return;
    }
    const typesInGraph = {};
    cy.nodes().forEach((node) => {
        const data = node.data();
        const category = data.category;
        const color = data.color;
        if (category && color && !typesInGraph[category]) {
            typesInGraph[category] = color;
        }
    });
    updateLegend(typesInGraph);
}

function resetDynamicFilterControls() {
    const typeContainer = document.getElementById('type-checkboxes');
    const subtypeContainer = document.getElementById('subtype-buttons');
    if (typeContainer) {
        typeContainer.innerHTML =
            '<span style="color: var(--text-muted); font-size: 0.78rem;">Load graph to populate.</span>';
    }
    if (subtypeContainer) {
        subtypeContainer.innerHTML =
            '<span style="color: var(--text-muted); font-size: 0.78rem;">Load graph to populate.</span>';
    }
}

function buildTypeAndSubtypeControls() {
    const typeContainer = document.getElementById('type-checkboxes');
    const subtypeContainer = document.getElementById('subtype-buttons');

    if (!cy || !typeContainer || !subtypeContainer) {
        return;
    }

    const types = Array.from(new Set(cy.nodes().map((node) => getNodeType(node)).filter(Boolean))).sort(
        (a, b) => a.localeCompare(b)
    );
    const subtypes = Array.from(
        new Set(cy.nodes().map((node) => getNodeSubtype(node)).filter(Boolean))
    ).sort((a, b) => a.localeCompare(b));

    if (types.length === 0) {
        typeContainer.innerHTML =
            '<span style="color: var(--text-muted); font-size: 0.78rem;">No types in graph.</span>';
    } else {
        typeContainer.innerHTML = '';
        types.forEach((type) => {
            if (typeof controlState.hiddenTypes[type] === 'undefined') {
                controlState.hiddenTypes[type] = false;
            }
            const item = document.createElement('label');
            item.className = 'type-filter-item';
            const checkbox = document.createElement('input');
            checkbox.type = 'checkbox';
            checkbox.checked = !controlState.hiddenTypes[type];
            checkbox.addEventListener('change', () => {
                controlState.hiddenTypes[type] = !checkbox.checked;
                persistControls();
                applyFiltersAndStyles({ centerSearch: false });
            });
            item.appendChild(checkbox);
            item.appendChild(document.createTextNode(type));
            typeContainer.appendChild(item);
        });
    }

    if (subtypes.length === 0) {
        subtypeContainer.innerHTML =
            '<span style="color: var(--text-muted); font-size: 0.78rem;">No subtypes in graph.</span>';
    } else {
        subtypeContainer.innerHTML = '';
        subtypes.forEach((subtype) => {
            if (typeof controlState.mutedSubtypes[subtype] === 'undefined') {
                controlState.mutedSubtypes[subtype] = false;
            }
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'subtype-chip';
            btn.textContent = subtype;
            btn.classList.toggle('active', controlState.mutedSubtypes[subtype]);
            btn.addEventListener('click', () => {
                controlState.mutedSubtypes[subtype] = !controlState.mutedSubtypes[subtype];
                btn.classList.toggle('active', controlState.mutedSubtypes[subtype]);
                persistControls();
                applyFiltersAndStyles({ centerSearch: false });
            });
            subtypeContainer.appendChild(btn);
        });
    }

    persistControls();
}

function nodeMatchesQuery(node, query) {
    if (!query) {
        return false;
    }
    const normalized = query.toLowerCase();
    const values = [
        node.id(),
        node.data('name'),
        node.data('euid'),
        node.data('type'),
        node.data('category'),
        node.data('subtype'),
    ];
    return values.some((value) => String(value || '').toLowerCase().includes(normalized));
}

function getDistanceVisibleNodeIds(distance) {
    if (!cy || distance <= 0) {
        return null;
    }

    let centerNode = cy.$('node:selected').first();
    if (!centerNode || centerNode.length === 0 || centerNode.style('display') === 'none') {
        const startEuid = (document.getElementById('start-euid')?.value || '').trim();
        if (startEuid) {
            centerNode = cy.getElementById(startEuid);
        }
    }
    if (!centerNode || centerNode.length === 0 || centerNode.style('display') === 'none') {
        centerNode = cy.nodes().filter((node) => node.style('display') !== 'none').first();
    }
    if (!centerNode || centerNode.length === 0) {
        return null;
    }

    const visible = new Set([centerNode.id()]);
    cy.elements().bfs({
        roots: centerNode,
        directed: false,
        visit: (v, _e, _u, _i, depth) => {
            if (depth <= distance && v.isNode()) {
                visible.add(v.id());
            }
        },
    });
    return visible;
}

function applyFiltersAndStyles(options = {}) {
    const { centerSearch = false } = options;
    if (!cy) {
        return [];
    }

    syncControlStateFromUI();

    const edgeThreshold = Math.max(0, Number.parseInt(controlState.edgeThreshold, 10) || 0);
    const distance = Math.max(0, Number.parseInt(controlState.distance, 10) || 0);
    const searchQuery = String(controlState.searchQuery || '').trim();
    const transparencyDisplay = document.getElementById('transparency-display');
    const distanceDisplay = document.getElementById('distance-display');

    if (transparencyDisplay) {
        transparencyDisplay.textContent = String(edgeThreshold);
    }
    if (distanceDisplay) {
        distanceDisplay.textContent = String(distance);
    }

    const distanceVisible = getDistanceVisibleNodeIds(distance);
    const visibleNodeIds = new Set();

    cy.batch(() => {
        cy.nodes().forEach((node) => {
            const type = getNodeType(node);
            const passType = !controlState.hiddenTypes[type];
            const passDistance = !distanceVisible || distanceVisible.has(node.id());
            const visible = passType && passDistance;
            node.style('display', visible ? 'element' : 'none');
            node.removeClass('transparent');
            node.removeClass('subtype-muted');
            node.removeClass('search-match');
            if (visible) {
                visibleNodeIds.add(node.id());
            }
        });

        cy.edges().forEach((edge) => {
            const sourceVisible = visibleNodeIds.has(edge.source().id());
            const targetVisible = visibleNodeIds.has(edge.target().id());
            const visible = sourceVisible && targetVisible;
            edge.style('display', visible ? 'element' : 'none');
            edge.removeClass('transparent');
            edge.removeClass('subtype-muted');
        });

        cy.nodes().forEach((node) => {
            if (node.style('display') === 'none') {
                return;
            }
            const subtype = getNodeSubtype(node);
            if (controlState.mutedSubtypes[subtype]) {
                node.addClass('subtype-muted');
            }
        });

        cy.edges().forEach((edge) => {
            if (edge.style('display') === 'none') {
                return;
            }
            if (edge.source().hasClass('subtype-muted') || edge.target().hasClass('subtype-muted')) {
                edge.addClass('subtype-muted');
            }
        });

        cy.nodes().forEach((node) => {
            if (node.style('display') === 'none') {
                return;
            }
            const visibleEdges = node.connectedEdges().filter((edge) => edge.style('display') !== 'none');
            if (visibleEdges.length <= edgeThreshold) {
                node.addClass('transparent');
                visibleEdges.forEach((edge) => edge.addClass('transparent'));
            }
        });
    });

    const matches = [];
    if (searchQuery) {
        cy.nodes().forEach((node) => {
            if (node.style('display') === 'none') {
                return;
            }
            if (nodeMatchesQuery(node, searchQuery)) {
                node.addClass('search-match');
                matches.push(node);
            }
        });
    }

    if (centerSearch) {
        if (searchQuery && matches.length > 0) {
            const firstMatch = matches[0];
            cy.animate({
                center: { eles: firstMatch },
                zoom: Math.max(cy.zoom(), 1.2),
            }, { duration: 280 });
            setStatus(`Search matched ${matches.length} node(s).`, 'ok');
        } else if (searchQuery) {
            setStatus(`No nodes matched search: ${searchQuery}`, 'warn');
        }
    }

    return matches;
}

function initCytoscape(container, elements) {
    if (cy) {
        cy.destroy();
    }

    installKeyboardHandlers();
    clearPendingLineageSelection();

    container.oncontextmenu = (evt) => {
        evt.preventDefault();
    };

    cy = cytoscape({
        container: container,
        elements: elements,
        style: cytoscapeStyle,
        // Apply the selected layout once, after the controls have loaded.
        layout: { name: 'preset' },
        minZoom: 0.1,
        maxZoom: 3,
        wheelSensitivity: 0.3,
    });
    window.cy = cy;

    // Left click on node.
    cy.on('tap', 'node', async function(evt) {
        const node = evt.target;
        if (CAN_MUTATE && pendingLineageChildId) {
            const childId = pendingLineageChildId;
            const parentId = node.id();

            if (childId === parentId) {
                setStatus('Child and parent cannot be the same node.', 'warn');
                clearPendingLineageSelection();
                return;
            }

            const child = cy.getElementById(childId);
            const relationshipType = await pickRelationshipType(childId, parentId);
            if (!relationshipType) {
                clearPendingLineageSelection();
                setStatus('Edge creation cancelled.', 'warn');
                return;
            }

            try {
                await createLineageEdge(child, node, relationshipType);
            } catch (error) {
                console.error('Edge creation failed:', error);
                setStatus(`Edge creation failed: ${error.message}`, 'error');
            } finally {
                clearPendingLineageSelection();
            }
            return;
        }

        if (CAN_MUTATE && keyState.l) {
            setPendingLineageChild(node);
            return;
        }

        if (keyState.n) {
            runNeighborhoodFromNode(node);
            return;
        }

        void showNodeInfo(node.data());
        if (registerTapSequence(node.id(), 'left')) {
            runWaveFromNode(node, 'children');
        }
    });

    // Right click on node.
    cy.on('cxttap', 'node', async function(evt) {
        const node = evt.target;

        if (CAN_MUTATE && keyState.d) {
            await deleteGraphObject(node);
            return;
        }

        showNodeInfo(node.data());

        if (registerTapSequence(node.id(), 'right')) {
            runWaveFromNode(node, 'parents');
        }
    });

    // Left click on edge.
    cy.on('tap', 'edge', function(evt) {
        const edge = evt.target;
        showEdgeInfo(edge.data());
    });

    // Right click on edge.
    cy.on('cxttap', 'edge', async function(evt) {
        const edge = evt.target;

        if (CAN_MUTATE && keyState.d) {
            await deleteGraphObject(edge);
            return;
        }

        showEdgeInfo(edge.data());
    });

    // Opening a record is explicit. Repeated taps are reserved for traversal.
    setStatus('Ready.', '');
    return cy;
}

function escapeHtml(value) {
    return String(value)
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;')
        .replaceAll("'", '&#39;');
}

function prettyJson(value) {
    if (value === undefined) {
        return '{}';
    }
    return JSON.stringify(value === null ? {} : value, null, 2);
}

function topLevelRowValue(key, value) {
    if (value === null || value === undefined || value === '') {
        return '<span style="color: var(--text-muted);">-</span>';
    }
    if (key === 'json_addl') {
        return '<span style="color: var(--text-muted);">See JSON section below</span>';
    }
    if (typeof value === 'object') {
        return `<code>${escapeHtml(JSON.stringify(value))}</code>`;
    }
    return escapeHtml(String(value));
}

function currentStartEuid() {
    return document.getElementById('start-euid').value;
}

function updateHistoryState() {
    const params = new URLSearchParams(loadedQuery);
    if (!loadedQuery.start_euid) params.delete('start_euid');
    window.history.replaceState({}, '', `${tapdbUrl('/graph')}?${params.toString()}`);
}

function snapshotElements() {
    if (!cy) {
        return { nodes: [], edges: [] };
    }
    return {
        nodes: cy.nodes().map((node) => ({ data: { ...node.data() } })),
        edges: cy.edges().map((edge) => ({ data: { ...edge.data() } })),
    };
}

function escapeMermaidText(value) {
    return String(value || '')
        .replaceAll('\\', '\\\\')
        .replaceAll('"', '\\"')
        .replaceAll('\r', ' ')
        .replaceAll('\n', ' ');
}

function mermaidNodeLabel(data) {
    const id = String(data.id || '').trim();
    const display = String(data.display_label || data.name || '').trim();
    if (display && display !== id) {
        return `${id} | ${display}`;
    }
    return id || display || 'node';
}

function buildMermaidSource(elements) {
    const nodes = Array.isArray(elements.nodes) ? [...elements.nodes] : [];
    const edges = Array.isArray(elements.edges) ? [...elements.edges] : [];
    if (nodes.length === 0) {
        return 'flowchart TD\n  empty["No visible graph data"]';
    }

    nodes.sort((left, right) => String((left.data || {}).id || '').localeCompare(String((right.data || {}).id || '')));
    edges.sort((left, right) => String((left.data || {}).id || '').localeCompare(String((right.data || {}).id || '')));

    const nodeIdMap = new Map();
    const lines = ['flowchart TD'];

    nodes.forEach((node, index) => {
        const data = node.data || {};
        const originalId = String(data.id || '').trim();
        if (!originalId) {
            return;
        }
        const mermaidId = `N${index + 1}`;
        nodeIdMap.set(originalId, mermaidId);
        lines.push(`  ${mermaidId}["${escapeMermaidText(mermaidNodeLabel(data))}"]`);
    });

    edges.forEach((edge) => {
        const data = edge.data || {};
        const source = nodeIdMap.get(String(data.source || '').trim());
        const target = nodeIdMap.get(String(data.target || '').trim());
        if (!source || !target) {
            return;
        }
        const relationship = escapeMermaidText(data.relationship_type || 'related_to');
        lines.push(`  ${source} -->|${relationship}| ${target}`);
    });

    return lines.join('\n');
}

function renderMermaidSource() {
    const el = document.getElementById('graph-mermaid-source');
    const saveBtn = document.getElementById('graph-save');
    if (!el) {
        return;
    }
    const elements = snapshotElements();
    const hasGraph = elements.nodes.length > 0;
    el.textContent = hasGraph ? buildMermaidSource(elements) : 'Load a graph to generate Mermaid.';
    if (saveBtn) {
        saveBtn.disabled = !hasGraph;
    }
}

function downloadText(content, filename, mimeType) {
    const blob = new Blob([content], { type: mimeType });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
}

function dagFilenamePrefix() {
    return (loadedQuery.start_euid || 'graph')
        .replaceAll(/[^A-Za-z0-9._-]+/g, '-')
        .replaceAll(/^-+|-+$/g, '') || 'graph';
}

function saveDag() {
    const elements = snapshotElements();
    if (elements.nodes.length === 0) {
        setStatus('Load a graph before saving DAG data.', 'warn');
        return;
    }

    const payload = {
        generated_at: new Date().toISOString(),
        request: {
            graph_page_path: tapdbUrl('/graph'),
            ...loadedQuery,
            start_euid: loadedQuery.start_euid || null,
        },
        meta: {
            ...currentGraphMeta,
            node_count: elements.nodes.length,
            edge_count: elements.edges.length,
            visualized: true,
        },
        elements,
        mermaid: buildMermaidSource(elements),
    };
    const timestamp = new Date().toISOString().replaceAll(/[-:]/g, '').replace(/\.\d+Z$/, 'Z');
    downloadText(
        JSON.stringify(payload, null, 2),
        `tapdb-dag-${dagFilenamePrefix()}-${timestamp}.json`,
        'application/json'
    );
    setStatus('Saved DAG data.', 'ok');
}

function renderNoData(message) {
    const container = document.getElementById('tapdb-graph');
    const detail = document.getElementById('node-info-content');
    if (!container) {
        return;
    }
    if (cy) {
        cy.destroy();
        cy = null;
        window.cy = null;
    }
    container.innerHTML = `<div class="loading">${escapeHtml(message)}</div>`;
    currentGraphMeta = {};
    resetDynamicFilterControls();
    updateLegend({});
    renderMermaidSource();
    if (detail) {
        detail.innerHTML = '<p style="color: var(--text-muted);">Click a node or edge to see details</p>';
    }
}

function chooseFocusNode(preferredId = '', matches = []) {
    if (!cy) {
        return null;
    }

    const preferred = preferredId ? cy.getElementById(preferredId) : null;
    if (preferred && preferred.length > 0 && preferred.style('display') !== 'none') {
        return preferred;
    }

    const selected = cy.$('node:selected').filter((node) => node.style('display') !== 'none').first();
    if (selected && selected.length > 0) {
        return selected;
    }

    const firstMatch = Array.isArray(matches) && matches.length > 0 ? matches[0] : null;
    if (firstMatch && firstMatch.id) {
        const firstMatchCollection = cy.getElementById(firstMatch.id());
        if (firstMatchCollection && firstMatchCollection.length > 0 && firstMatchCollection.style('display') !== 'none') {
            return firstMatchCollection;
        }
    }

    const visibleNodes = cy.nodes().filter((node) => node.style('display') !== 'none');
    if (!visibleNodes || visibleNodes.length === 0) {
        return null;
    }

    const randomIndex = Math.floor(Math.random() * visibleNodes.length);
    return visibleNodes.eq(randomIndex);
}

function ensureGraphSelection(options = {}) {
    const { preferredId = '', matches = [] } = options;
    const node = chooseFocusNode(preferredId, matches);
    if (!node || node.length === 0) {
        return null;
    }

    cy.nodes().unselect();
    node.select();
    cy.animate({
        center: { eles: node },
        zoom: Math.max(cy.zoom(), 1.2),
    }, { duration: 280 });
    const data = node.data();
    showNodeInfo(data);
    return node;
}

function renderExternalRefs(refs) {
    if (!Array.isArray(refs) || refs.length === 0) {
        return '';
    }
    const rows = refs.map((ref) => {
        return `
            <div style="border:1px solid var(--border-color); border-radius:6px; padding:0.65rem; margin-bottom:0.6rem;">
                <div style="font-weight:600;">${escapeHtml(ref.target_service_id)} :: ${escapeHtml(ref.target_object_euid)}</div>
                <div style="font-size:0.82rem; color:var(--text-muted); margin:0.25rem 0 0.5rem 0;">
                    ${escapeHtml(ref.relationship_type || 'related')} · ${escapeHtml(ref.assertion_authority || '-')}
                    ${ref.target_tenant_id ? ` · tenant ${escapeHtml(ref.target_tenant_id)}` : ''}
                    ${ref.target_object_kind ? ` · ${escapeHtml(ref.target_object_kind)}` : ''}
                </div>
                <div style="font-size:0.78rem; color:var(--text-muted);">Asserted ${escapeHtml(ref.asserted_at || '-')} · XRF ${escapeHtml(ref.external_reference_euid || '-')} · lineage ${escapeHtml(ref.lineage_euid || '-')}</div>
                <div style="font-size:0.78rem; color:var(--text-muted);">${escapeHtml(ref.assertion_provenance || '')}</div>
            </div>
        `;
    }).join('');
    return `<div class="details-section-title">Federated TapDB References (read-only)</div>${rows}`;
}

function safeHttpsHref(value) {
    try {
        const parsed = new URL(String(value || ''));
        if (parsed.protocol !== 'https:' || parsed.username || parsed.password || parsed.hash) {
            return '';
        }
        return parsed.href;
    } catch (_err) {
        return '';
    }
}

function renderExternalIdentifiers(identifiers) {
    if (!Array.isArray(identifiers) || identifiers.length === 0) {
        return '';
    }
    const rows = identifiers.map((identifier) => {
        const canonicalHref = safeHttpsHref(identifier.canonical_uri);
        const uri = canonicalHref
            ? `<a href="${escapeHtml(canonicalHref)}" target="_blank" rel="noopener noreferrer">Canonical HTTPS URI</a>`
            : '';
        return `
            <div style="border:1px solid var(--border-color); border-radius:6px; padding:0.65rem; margin-bottom:0.6rem;">
                <div style="font-weight:600;">${escapeHtml(identifier.namespace)} / ${escapeHtml(identifier.kind)} / ${escapeHtml(identifier.value)}</div>
                <div style="font-size:0.82rem; color:var(--text-muted); margin:0.25rem 0 0.5rem 0;">
                    ${escapeHtml(identifier.scope)} · ${escapeHtml(identifier.relationship_type || 'related')} · ${escapeHtml(identifier.assertion_authority || '-')}
                </div>
                <div style="font-size:0.78rem; color:var(--text-muted);">Asserted ${escapeHtml(identifier.asserted_at || '-')} · XRF ${escapeHtml(identifier.external_reference_euid || '-')} · lineage ${escapeHtml(identifier.lineage_euid || '-')}</div>
                <div style="font-size:0.78rem; color:var(--text-muted);">${escapeHtml(identifier.assertion_provenance || '')}</div>
                ${uri}
            </div>
        `;
    }).join('');
    return `<div class="details-section-title">Opaque External Identifiers (non-expandable)</div>${rows}`;
}

function renderDetailsPanel({ euid, objectData, graphData, isNode, full = false }) {
    ++detailRequest;
    const snapshot = graphSnapshot;
    const content = document.getElementById('node-info-content');
    if (!content) {
        return;
    }

    const merged = { ...(objectData || {}) };
    if (!Object.prototype.hasOwnProperty.call(merged, 'euid')) {
        merged.euid = euid;
    }

    const preferredKeys = [
        'uuid',
        'euid',
        'name',
        'type',
        'obj_type',
        'category',
        'subtype',
        'version',
        'bstatus',
        'source',
        'target',
        'relationship_type',
        'created_dt',
        'json_addl',
    ];
    const remainingKeys = Object.keys(merged)
        .filter((k) => !preferredKeys.includes(k) && k !== 'external_refs' && k !== 'external_identifiers')
        .sort();
    const keys = preferredKeys.filter((k) => Object.prototype.hasOwnProperty.call(merged, k)).concat(remainingKeys);

    const topLevelRows = keys.map((key) => `
        <div class="detail-key">${escapeHtml(key)}</div>
        <div class="detail-value">${topLevelRowValue(key, merged[key])}</div>
    `).join('');

    const rawObjectPayload = objectData || {};
    const graphPayload = graphData || {};
    const jsonPayload = Object.prototype.hasOwnProperty.call(merged, 'properties')
        ? merged.properties
        : (merged.json_addl || {});
    const externalRefs = Array.isArray(merged.external_refs) ? merged.external_refs : [];
    const externalIdentifiers = Array.isArray(merged.external_identifiers) ? merged.external_identifiers : [];
    const externalRefSection = isNode ? renderExternalRefs(externalRefs) : '';
    const externalIdentifierSection = isNode ? renderExternalIdentifiers(externalIdentifiers) : '';
    const graphNodeId = graphData && graphData.id ? graphData.id : euid;
    const diagnostics = [graphData?.traversal_boundary, ...(graphData?.graph_issues || [])].filter(Boolean);
    const diagnosticSection = diagnostics.length ?
        `<div class="details-section-title">Not traversed</div>` + diagnostics.map((issue) =>
            `<div>${escapeHtml(issue.message)}${issue.lineage_euid ? ` (${escapeHtml(issue.lineage_euid)})` : ''}</div>`
        ).join('') : '';

    const actions = `
        <div style="display: flex; gap: 0.5rem; flex-wrap: wrap; margin-bottom: 0.8rem;">
            <a href="${tapdbUrl(`/object/${encodeURIComponent(euid)}`)}" class="btn">View Details</a>
            ${isNode ? '<button type="button" data-center class="btn">Center on Node</button>' : ''}
            ${full ? '' : '<button type="button" data-details class="btn">Load full details</button>'}
        </div>
    `;

    content.innerHTML = `
        ${actions}
        ${diagnosticSection}
        <div class="details-section-title">Top-Level Properties</div>
        <div class="details-grid">${topLevelRows || '<span style="color: var(--text-muted);">No properties.</span>'}</div>
        <div class="details-section-title">${full ? 'Raw Object JSON' : 'Loaded snapshot'}</div>
        <pre class="json-block">${escapeHtml(prettyJson(rawObjectPayload))}</pre>
        ${externalRefSection}
        ${externalIdentifierSection}
        <div class="details-section-title">Canonical Properties</div>
        <pre class="json-block">${escapeHtml(prettyJson(jsonPayload))}</pre>
        <div class="details-section-title">Graph Payload</div>
        <pre class="json-block">${escapeHtml(prettyJson(graphPayload))}</pre>
    `;
    content.querySelector('[data-center]')?.addEventListener('click', () => centerOnNode(graphNodeId));
    const load = content.querySelector('[data-details]');
    if (!load) return;
    load.addEventListener('click', async () => {
        if (browserView || snapshot !== graphSnapshot || load.disabled) return;
        const request = ++detailRequest;
        const isCurrent = () => request === detailRequest && snapshot === graphSnapshot && load.isConnected;
        load.disabled = true;
        try {
            const details = await fetchObjectData(euid);
            if (!isCurrent()) return;
            renderDetailsPanel({euid, objectData: details, graphData, isNode, full: true});
            content.querySelector('a')?.focus({preventScroll: true});
        } catch (error) {
            if (!isCurrent()) return;
            load.disabled = false;
            setStatus(error.message, 'error');
        }
    });
}

async function fetchObjectData(euid) {
    const response = await fetch(tapdbUrl(`/api/dag/v2/object/${encodeURIComponent(euid)}`), {
        headers: {
            Accept: 'application/json',
        },
    });
    if (!response.ok) {
        throw new Error(`Failed to load object details (${response.status})`);
    }
    return response.json();
}

function showNodeInfo(data) {
    renderDetailsPanel({euid: data.id, objectData: data, graphData: data, isNode: true});
}

function showEdgeInfo(data) {
    renderDetailsPanel({euid: data.id, objectData: data, graphData: data, isNode: false});
}

function centerOnNode(nodeId) {
    if (!cy) {
        return false;
    }
    const node = cy.getElementById(nodeId);
    if (!node || node.length === 0 || node.style('display') === 'none') {
        return false;
    }
    cy.animate({
        center: { eles: node },
        zoom: Math.max(cy.zoom(), 1.45),
    }, { duration: 300 });
    node.select();
    return true;
}

function applyLayout(shouldPersist = true) {
    if (!cy) {
        return;
    }

    const layoutName = document.getElementById('layout-select').value;
    const layoutOptions = {
        dagre: { name: 'dagre', rankDir: 'TB', nodeSep: 50, rankSep: 80 },
        cose: { name: 'cose', animate: true, animationDuration: 500 },
        breadthfirst: { name: 'breadthfirst', directed: true, spacingFactor: 1.5 },
        circle: { name: 'circle' },
        grid: { name: 'grid' },
    };

    controlState.layout = layoutName;
    if (shouldPersist) {
        persistControls();
    }
    cy.layout(layoutOptions[layoutName] || { name: layoutName }).run();
}

function applySearch(center = true) {
    syncControlStateFromUI();
    persistControls();
    return applyFiltersAndStyles({ centerSearch: center });
}

function findAndCenterByEuid(explicitEuid = '') {
    if (!cy) {
        return false;
    }
    const inputEl = document.getElementById('find-euid');
    const value = (explicitEuid || inputEl?.value || '').trim();
    if (!value) {
        setStatus('Enter an EUID to find.', 'warn');
        return false;
    }

    const node = cy.getElementById(value);
    if (!node || node.length === 0 || node.style('display') === 'none') {
        setStatus(`EUID not found in current graph view: ${value}`, 'warn');
        return false;
    }

    centerOnNode(value);
    void showNodeInfo(node.data());
    setStatus(`Centered on ${value}.`, 'ok');
    return true;
}

function renderSnapshotViews() {
    const nodes = document.getElementById('graph-nodes');
    const edges = document.getElementById('graph-edges');
    const json = document.getElementById('tapdb-graph-payload');
    nodes.replaceChildren();
    edges.replaceChildren();
    json.textContent = '';
    if (!graphSnapshot) return;
    if (document.getElementById('graph-json').open) {
        json.textContent = JSON.stringify(graphSnapshot, null, 2);
    }
    if (!document.getElementById('graph-tables').open) return;

    function objectCell(row, euid) {
        const link = document.createElement('a');
        link.href = tapdbUrl(`/object/${encodeURIComponent(euid)}`);
        link.textContent = euid;
        row.insertCell().append(link);
    }
    for (const {data} of graphSnapshot.elements.nodes) {
        const row = nodes.insertRow();
        objectCell(row, data.euid);
        row.insertCell().textContent = data.display_label;
        row.insertCell().textContent = `${data.category}/${data.type}`;
    }
    for (const {data} of graphSnapshot.elements.edges) {
        const row = edges.insertRow();
        objectCell(row, data.euid);
        objectCell(row, data.source);
        objectCell(row, data.target);
        row.insertCell().textContent = data.relationship_type;
    }
}

function closeBrowser() {
    ++detailRequest;
    if (browserView) {
        browserView.destroy();
        browserView = null;
        document.getElementById('graph-browser').hidden = true;
        document.getElementById('graph-layout').hidden = false;
        cy?.resize();
        const details = document.querySelector('#node-info-content [data-details]');
        if (details) details.disabled = false;
    }
    const toggle = document.getElementById('graph-browse');
    toggle.disabled = !graphSnapshot;
    toggle.textContent = 'Explore loaded lineage';
    toggle.setAttribute('aria-expanded', 'false');
}

function toggleBrowser() {
    const toggle = document.getElementById('graph-browse');
    if (browserView) {
        closeBrowser();
        toggle.focus();
        return;
    }
    if (!graphSnapshot) return;
    ++detailRequest;
    for (const key of Object.keys(keyState)) keyState[key] = false;
    clearPendingLineageSelection();
    const host = document.getElementById('graph-browser');
    const root = loadedQuery?.start_euid;
    host.hidden = false;
    try {
        const nodes = graphSnapshot.elements.nodes;
        const snapshot = graphSnapshot;
        browserView = TapDBGraphBrowser.mount(host, snapshot, {
            root: nodes.some(item => item.data.id === root) ? root : undefined,
            onOpen: item => {
                if (snapshot !== graphSnapshot || item.owner !== snapshot.meta.service_id) return;
                window.location.assign(tapdbUrl('/object/' + encodeURIComponent(item.euid)));
            },
        });
        document.getElementById('graph-layout').hidden = true;
        toggle.textContent = 'Back to Graph Explorer';
        toggle.setAttribute('aria-expanded', 'true');
    } catch (error) {
        host.hidden = true;
        setStatus('Cannot display lineage. ' + error.message, 'error');
    }
}

function invalidateSnapshot() {
    graphSnapshot = null;
    closeBrowser();
    currentGraphMeta = {};
    renderSnapshotViews();
    const notice = document.getElementById('graph-truncation');
    notice.hidden = false;
    notice.textContent = 'Graph edited. Load Graph to refresh the snapshot, tables and JSON.';
}

async function loadGraph() {
    syncControlStateFromUI();
    persistControls();

    const startEuid = currentStartEuid();
    const query = {
        start_euid: startEuid,
        depth: document.getElementById('depth').valueAsNumber,
        max_nodes: document.getElementById('max-nodes').valueAsNumber,
        max_edges: document.getElementById('max-edges').valueAsNumber,
    };
    const requestId = ++graphRequest;

    const container = document.getElementById('tapdb-graph');
    clearPendingLineageSelection();
    graphSnapshot = null;
    closeBrowser();
    renderSnapshotViews();
    const notice = document.getElementById('graph-truncation');
    notice.hidden = true;
    renderNoData('Loading graph data...');

    try {
        const url = `${tapdbUrl('/api/graph')}?${new URLSearchParams(query)}`;
        const response = await fetch(url, {
            headers: { Accept: 'application/json' },
        });
        const data = await response.json();
        if (requestId !== graphRequest) return;
        if (!response.ok) {
            throw new Error(typeof data.detail === 'string'
                ? data.detail : JSON.stringify(data.detail ?? data));
        }

        const elements = data.elements;
        graphSnapshot = data;
        loadedQuery = query;
        document.getElementById('graph-browse').disabled = false;
        notice.hidden = !(data.meta.partial || data.meta.truncated);
        notice.textContent = data.meta.truncated
            ? 'Result truncated. ' + (data.meta.truncation_reason || 'Showing only the loaded graph.')
            : data.meta.partial ? 'Partial graph. Some branches could not be traversed.' : '';
        renderSnapshotViews();
        const nodes = elements.nodes.map((node) => {
            const data = { ...node.data };
            if (data.traversal_boundary) {
                const reason = data.traversal_boundary.code === 'unsupported_external_reference'
                    ? 'Unsupported reference' : 'Node error';
                data.boundary_label = `${data.id}\n${reason}\nNot traversed`;
            } else if (data.graph_issues?.length) {
                data.boundary_label = `${data.id}\nSome links not traversed`;
            }
            data.color = data.color || colorForCategory(data.category || data.type || 'unknown');
            return { data };
        });
        const edges = elements.edges.map(edge => ({data: {...edge.data}}));
        currentGraphMeta = { ...(data.meta || {}) };

        if (nodes.length === 0) {
            const message = notice.hidden ? 'No graph data found for this query.' : notice.textContent;
            renderNoData(message);
            setStatus(message, 'warn');
            updateHistoryState();
            return;
        }

        container.innerHTML = '';
        initCytoscape(container, { nodes, edges });

        // Build dynamic legend from node categories in the graph.
        const typesInGraph = {};
        nodes.forEach((node) => {
            const category = node.data.category;
            const color = node.data.color;
            if (category && !typesInGraph[category]) {
                typesInGraph[category] = color;
            }
        });
        updateLegend(typesInGraph);
        buildTypeAndSubtypeControls();
        applyControlStateToUI();
        applyLayout(false);
        const matches = applyFiltersAndStyles({ centerSearch: !!controlState.searchQuery });
        ensureGraphSelection({ preferredId: startEuid, matches });
        renderMermaidSource();

        updateHistoryState();
        const meta = data.meta || {};
        if (meta.partial) {
            setStatus(
                `Loaded ${nodes.length} nodes and ${edges.length} edges (partial); ` +
                `${meta.unsupported_external_references || 0} unsupported references, ` +
                `${meta.node_errors || 0} node errors, ` +
                `${meta.blocked_relationships || 0} relationships not traversed` +
                (meta.truncated ? ' (truncated).' : '.'),
                'warn'
            );
        } else if (meta.truncated) {
            setStatus(
                `Loaded ${meta.node_count || nodes.length} nodes and ${meta.edge_count || edges.length} edges (truncated).`,
                'warn'
            );
        } else {
            setStatus(
                `Loaded ${meta.node_count || nodes.length} nodes and ${meta.edge_count || edges.length} edges.`,
                'ok'
            );
        }

    } catch (error) {
        if (requestId !== graphRequest) return;
        console.error('Error loading graph:', error);
        renderNoData(`Error loading graph: ${error.message}`);
        setStatus(`Load failed: ${error.message}`, 'error');
    }
}

function updateLegend(typesInGraph) {
    const legendContainer = document.getElementById('legend-items');
    if (!legendContainer) {
        return;
    }

    if (Object.keys(typesInGraph).length === 0) {
        legendContainer.innerHTML = '<span style="color: var(--text-muted); font-size: 0.85rem;">No visible nodes.</span>';
        return;
    }

    const sortedTypes = Object.keys(typesInGraph).sort();

    legendContainer.innerHTML = sortedTypes.map((type) => `
        <div class="legend-item">
            <div class="legend-color" style="background:${typesInGraph[type]}"></div>
            ${escapeHtml(type)}
        </div>
    `).join('');
}

function initGraphPage() {
    document.getElementById('graph-browse').addEventListener('click', toggleBrowser);
    document.getElementById('graph-tables').addEventListener('toggle', renderSnapshotViews);
    document.getElementById('graph-json').addEventListener('toggle', renderSnapshotViews);
    loadPersistedControls();
    applyControlStateToUI();
    bindControlEvents();
    resetDynamicFilterControls();
    renderMermaidSource();
    void loadGraph();
}

window.initGraphPage = initGraphPage;
window.loadGraph = loadGraph;
window.applyLayout = applyLayout;
window.applySearch = applySearch;
window.findAndCenterByEuid = findAndCenterByEuid;
window.centerOnNode = centerOnNode;
window.saveDag = saveDag;
