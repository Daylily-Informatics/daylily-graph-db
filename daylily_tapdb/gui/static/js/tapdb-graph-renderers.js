/* Read-only drawing adapters. Nothing here loads data or changes record direction. */
(() => {
    'use strict';

    const WIDTH = 240;
    const GAP = 52;
    const SVG = 'http://www.w3.org/2000/svg';
    const PALETTE = [
        '#0369a1', '#a74808', '#08775f', '#a3376d', '#6350b8', '#2563b8',
        '#a33232', '#527526', '#0b7487', '#964bb2', '#876011', '#475b77',
    ];
    let serial = 0;

    function color(name) {
        let hash = 2166136261;
        for (const ch of String(name)) hash = Math.imul(hash ^ ch.codePointAt(0), 16777619);
        return PALETTE[(hash >>> 0) % PALETTE.length];
    }

    function element(tag, attrs = {}, text) {
        const el = document.createElementNS(SVG, tag);
        for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
        if (text !== undefined) el.textContent = text;
        return el;
    }

    // Paint servers, URLs and references to external resources are not theme colors.
    function paint(value) {
        if (typeof value !== 'string' || !CSS.supports('color', value) ||
            /(?:url|var)\s*\(/i.test(value)) {
            throw new TypeError('Expected a concrete CSS color');
        }
        return value;
    }

    function edgeDisplay(edge, settings, options) {
        const extra = options.edgeStyle?.(edge) ?? {};
        const key = settings.edge_color === 'owner' ? edge.owner : edge.type;
        const stroke = extra.color === undefined ? color(key) : paint(extra.color);
        const width = extra.width ?? 2;
        const dash = extra.dash ?? (edge.cross ? 'dashed' : 'solid');
        if (!Number.isFinite(width) || width <= 0 || !['dashed', 'dotted', 'solid'].includes(dash)) {
            throw new TypeError('Invalid edge width or line pattern');
        }
        const identity = edge.euid || (edge.raw.lineage_euid && 'Assertion ' + edge.raw.lineage_euid);
        const title = [edge.type, edge.owner, identity, edge.projected && 'Display link']
            .filter(Boolean).join(' · ');
        return { stroke, width, dash, title };
    }

    function labelLines(node, labels, options) {
        const fields = [];
        if (node.foreign) {
            fields.push(node.foreign);
            if (!node.projected && node.euid) fields.push([node.owner, 'ref', node.euid].join(' '));
        } else if (node.euid && labels.includes('euid')) {
            fields.push(node.euid);
        }
        for (const ref of node.referenceIds ?? []) {
            const text = [ref.owner, 'ref', ref.euid].join(' ');
            if (!fields.includes(text)) fields.push(text);
        }
        if (labels.includes('name') && node.name && node.name !== node.euid && node.name !== node.foreign) {
            fields.push(node.name);
        }
        if (labels.includes('created') && node.created) fields.push(node.created);
        const kind = [labels.includes('type') && node.type, labels.includes('subtype') && node.subtype]
            .filter(Boolean).join(' / ');
        if (kind) fields.push(kind);
        const custom = options.nodeLabel?.(node, fields.join('\n'));
        if (custom === undefined) return fields;
        if (typeof custom !== 'string') throw new TypeError('nodeLabel must return plain text');
        return custom.split('\n');
    }

    // Both renderers use the same selectable card geometry and exact, plain-text labels.
    function card(node, frame, options, current) {
        const external = node.foreign || node.projected;
        const heading = external
            ? ['External reference', node.issuer].filter(Boolean).join(' · ')
            : [node.id === frame.root && 'Root', node.owner].filter(Boolean).join(' · ');
        const fields = labelLines(node, frame.settings.labels, options);
        const badges = [
            frame.markers.has(node.id) && '⚠ Branch warning',
            node.projected && 'Display only',
            (node.currentOnly || current?.has(node.id)) && 'Current only',
            node.groupCount && (node.groupCount + ' loaded links'),
        ].filter(Boolean);
        const lines = [];
        function add(text, role, limit) {
            const characters = Array.from(text);
            for (let i = 0; i < characters.length; i += limit) {
                lines.push({ text: characters.slice(i, i + limit).join(''), role });
            }
        }
        add(heading, 'header', 29);
        fields.forEach((text, i) => add(text, i === 0 ? 'primary' : 'detail', i === 0 ? 25 : 29));
        for (const badge of badges) add(badge, 'badge', 31);
        return {
            ...node, lines, height: Math.max(65, 26 + 17 * lines.length),
            title: [heading, ...fields, ...badges].join('\n'),
        };
    }

    function drawLabel(item, theme) {
        const group = element('g', {'font-family': 'system-ui, sans-serif', 'xml:space': 'preserve'});
        const left = -WIDTH / 2 + 14;
        const top = -item.height / 2 + 23;
        group.append(element('rect', {
            x: -WIDTH / 2 + 1, y: -item.height / 2 + 11, width: 4, height: item.height - 22,
            rx: 2, fill: color(item.owner || item.issuer),
        }));
        item.lines.forEach(({ text, role }, i) => {
            const primary = role === 'primary';
            group.append(element('text', {
                x: left, y: top + 17 * i, fill: role === 'badge' ? theme.accent : theme.foreground,
                'font-family': role === 'detail' || primary ? 'ui-monospace, monospace' : 'system-ui, sans-serif',
                'font-size': primary ? 13 : 11.5, 'font-weight': role === 'detail' ? 400 : 650,
                opacity: role === 'header' ? 0.76 : 1,
            }, text));
        });
        return group;
    }

    // The graph toolbar exposes equivalent actions on touch and keyboard. A modified
    // double tap is consumed here before selection, including a third tap in sequence.
    function gestures(container, options) {
        let key = '';
        let pending = null;
        const win = container.ownerDocument.defaultView;
        const down = e => {
            if (e.altKey || e.ctrlKey || e.metaKey || e.isComposing ||
                e.target?.isContentEditable || e.target?.closest?.('input,textarea,select,[role="textbox"]')) {
                key = '';
                return;
            }
            key = e.key.toLowerCase();
        };
        const clear = () => { key = ''; };
        win.addEventListener('keydown', down);
        win.addEventListener('keyup', clear);
        win.addEventListener('blur', clear);
        return {
            tap(id, isNode) {
                const now = performance.now();
                if (isNode && pending && pending.id === id && now - pending.time <= 450) {
                    if (pending.done) return;
                    if (pending.key === key) {
                        pending = { id, time: now, done: true };
                        options.onTrace(id, key === 'p' ? 'parents' : 'children');
                        return;
                    }
                }
                pending = null;
                if (isNode && (key === 'p' || key === 'c')) {
                    pending = { id, key, time: now };
                } else if (isNode && key === 'n') {
                    options.onNeighborhood(id);
                } else {
                    options.onSelect(id);
                }
            },
            destroy() {
                win.removeEventListener('keydown', down);
                win.removeEventListener('keyup', clear);
                win.removeEventListener('blur', clear);
            },
        };
    }

    function layerRanks(nodes, edges) {
        const degree = new Map(nodes.map(n => [n.id, 0]));
        const outputs = new Map(nodes.map(n => [n.id, []]));
        const ranks = new Map(degree);
        for (const edge of edges) {
            outputs.get(edge.source).push(edge.target);
            degree.set(edge.target, degree.get(edge.target) + 1);
        }
        const queue = nodes.filter(n => !degree.get(n.id)).map(n => n.id);
        for (const id of queue) {
            for (const child of outputs.get(id)) {
                ranks.set(child, Math.max(ranks.get(child), ranks.get(id) + 1));
                degree.set(child, degree.get(child) - 1);
                if (!degree.get(child)) queue.push(child);
            }
        }
        return ranks;
    }

    // Place every dated node on its own owner's track. Equal instants share x.
    // Current records occupy a separate track and never establish a date.
    function timePositions(nodes, stride, events) {
        const ids = new Set(nodes.map(n => n.id));
        const columns = new Map();
        let index = 0;
        for (const event of events) {
            const dated = event.ids.filter(id => ids.has(id));
            if (dated.length) {
                for (const id of dated) columns.set(id, index);
                index++;
            }
        }
        const tracks = new Map();
        const current = [];
        for (const node of nodes) {
            if (!columns.has(node.id)) {
                current.push(node);
                continue;
            }
            if (!tracks.has(node.owner)) tracks.set(node.owner, []);
            tracks.get(node.owner).push(node);
        }
        const points = new Map();
        let row = 0;
        for (const track of tracks.values()) {
            const counts = new Map();
            for (const node of track) {
                const col = columns.get(node.id);
                const offset = counts.get(col) || 0;
                points.set(node.id, { x: col * (WIDTH + GAP), y: (row + offset) * stride });
                counts.set(col, offset + 1);
            }
            row += Math.max(...counts.values());
        }
        current.forEach((n, i) => points.set(n.id, {x: i * (WIDTH + GAP), y: row * stride}));
        return points;
    }

    function geometry(model, layout, stride, positions) {
        const points = new Map();
        if (layout === 'preset') {
            if (typeof positions !== 'function') throw new TypeError('Preset layout requires positions');
            for (const node of model.nodes) {
                const point = positions(node);
                if (!Number.isFinite(point?.x) || !Number.isFinite(point?.y)) {
                    throw new TypeError('Preset layout requires finite x and y for each node');
                }
                points.set(node.id, { x: point.x, y: point.y });
            }
            return points;
        }
        const hierarchy = layout === 'dagre';
        const rank = hierarchy ? layerRanks(model.nodes, model.edges) : null;
        const counts = new Map();
        for (const node of model.nodes) {
            const lane = hierarchy ? rank.get(node.id) : node.owner;
            if (!counts.has(lane)) counts.set(lane, {index: counts.size, count: 0});
            const slot = counts.get(lane);
            const column = hierarchy ? slot.count : slot.index;
            const row = hierarchy ? lane : slot.count;
            points.set(node.id, {x: column * (WIDTH + GAP), y: row * stride});
            slot.count++;
        }
        return points;
    }

    function scene(container, options, drawing) {
        const theme = {
            background: paint(options.theme?.background ?? '#ffffff'),
            foreground: paint(options.theme?.foreground ?? '#17263e'),
            accent: paint(options.theme?.accent ?? '#0369a1'),
        };
        const layer = element('svg', {width: '100%', height: '100%', 'aria-label': 'Lineage graph'});
        Object.assign(layer.style, {position: 'absolute', inset: '0', display: 'block'});
        const content = element('g');
        layer.append(content);
        const driver = drawing(container, layer, content, (...args) => interaction.tap(...args), theme, options);
        const interaction = gestures(container, options);
        container.append(layer);
        let layout = null;
        let points = null;
        let stride = 0;
        let populated = false;
        let selected = null;
        let pulsed = [];
        let timeline = options.timeline;
        let current = null;
        function focus(id) { driver.focus(id); }
        function select(id) {
            if (selected !== null) driver.mark(selected, 'selected', false);
            selected = id;
            if (selected !== null) driver.mark(id, 'selected', true);
        }
        function pulse(nodes, edges) {
            for (const id of pulsed) driver.mark(id, 'pulse', false);
            pulsed = [...nodes, ...edges];
            for (const id of pulsed) driver.mark(id, 'pulse', true);
        }
        const resize = new ResizeObserver(() => driver.resize());
        resize.observe(container);
        return {
            update(frame) {
                const next = frame.settings.layout;
                const first = layout !== next;
                const model = options.model ?? frame;
                if (next === 'timeline' && (!current || !options.model)) {
                    if (!options.timeline) timeline = globalThis.TapDBGraphModel.timeline(model);
                    current = new Set(timeline.current);
                }
                const cards = frame.nodes.map(node =>
                    card(node, frame, options, next === 'timeline' ? current : null));
                const height = Math.max(135, ...cards.map(n => n.height));
                const useDagre = drawing === cyDriver && next === 'dagre';
                if (first || height + GAP > stride || cards.some(n => !points.has(n.id))) {
                    stride = height + GAP;
                    if (useDagre) {
                        points = new Map();
                    } else if (next === 'timeline') {
                        points = timePositions(model.nodes, stride, timeline.events);
                    } else {
                        points = geometry(next === 'preset' ? frame : model, next, stride, options.positions);
                    }
                }
                const edges = frame.edges.map(edge => ({
                    ...edge, ...edgeDisplay(edge, frame.settings, options),
                    reverse: frame.settings.arrow_direction === 'child_to_parent',
                }));
                pulse([], []);
                driver.update(cards, edges, frame.markers, points, useDagre);
                layout = next;
                select(frame.selected ?? null);
                if (first || !populated) {
                    driver.fit();
                    if (frame.selected != null) focus(frame.selected);
                }
                populated = Boolean(cards.length);
            },
            select, focus, pulse, fit: driver.fit, zoom: driver.zoom,
            destroy() {
                resize.disconnect();
                interaction.destroy();
                driver.destroy();
                layer.remove();
                points = null;
            },
        };
    }

    function cyDriver(container, overlay, content, tap, theme, options) {
        const canvas = document.createElement('div');
        Object.assign(canvas.style, {position: 'absolute', inset: '0', zIndex: '0'});
        container.append(canvas);
        overlay.style.pointerEvents = 'none';
        overlay.setAttribute('aria-hidden', 'true');
        const cy = options.cytoscape({
            container: canvas, layout: { name: 'preset' }, elements: [],
            autounselectify: true, boxSelectionEnabled: false, minZoom: 0.01, maxZoom: 3,
            style: [
                {selector: 'node', style: {
                    shape: 'round-rectangle', width: WIDTH, height: 'data(height)',
                    'background-color': theme.background, 'border-width': 1.5, 'border-color': '#94a3b8',
                }},
                {selector: 'node.warning', style: {
                    'border-style': 'dashed', 'border-width': 2.5, 'border-color': '#b45309',
                }},
                {selector: 'edge', style: {
                    'line-color': 'data(stroke)', width: 'data(weight)', 'curve-style': 'bezier',
                    'line-style': 'data(dash)', 'arrow-scale': 1.25,
                    'target-arrow-color': 'data(stroke)', 'target-arrow-shape': 'triangle',
                    'source-arrow-color': 'data(stroke)',
                }},
                {selector: 'edge.reverse', style: {'source-arrow-shape': 'triangle', 'target-arrow-shape': 'none'}},
                {selector: 'node.selected', style: {'border-width': 3.5, 'border-color': theme.accent}},
                {selector: 'edge.selected', style: {width: 4}},
                {selector: '.pulse', style: {'overlay-color': theme.accent, 'overlay-opacity': 0.28, 'overlay-padding': 8}},
            ],
        });
        const labels = new Map();
        function viewport() {
            const {x, y} = cy.pan();
            content.setAttribute('transform', 'translate(' + x + ' ' + y + ') scale(' + cy.zoom() + ')');
        }
        function position(item) {
            const {x, y} = item.position();
            labels.get(item.id())?.setAttribute('transform', 'translate(' + x + ' ' + y + ')');
        }

        cy.on('tap', 'node, edge', ({target}) => tap(target.id(), target.isNode()));
        cy.on('mouseover', 'node, edge', ({target}) => { canvas.title = target.data('title'); });
        cy.on('mouseout', 'node, edge', () => { canvas.title = ''; });
        cy.on('pan zoom', viewport);
        cy.on('position', 'node', ({target}) => position(target));
        let manualPositions = null;
        cy.on('dragfree', 'node', ({target}) => {
            manualPositions?.set(target.id(), {...target.position()});
        });

        return {
            update(nodes, edges, markers, points, hierarchy) {
                const visible = new Set([...nodes, ...edges].map(item => item.id));
                manualPositions = hierarchy ? points : null;
                cy.autoungrabify(!hierarchy);
                const arrange = hierarchy && nodes.some(n => !points.has(n.id));
                cy.batch(() => {
                    cy.elements().forEach(item => {
                        if (visible.has(item.id())) return;
                        if (item.isNode()) {
                            labels.get(item.id())?.remove();
                            labels.delete(item.id());
                        }
                        item.remove();
                    });
                    for (const node of nodes) {
                        const id = node.id;
                        const data = { height: node.height, title: node.title };
                        let item = cy.getElementById(id);
                        if (item.empty()) item = cy.add({group: 'nodes', data: {id, ...data}});
                        else item.data(data);
                        item.toggleClass('warning', markers.has(id));
                        if (!arrange) item.position(points.get(id));
                        const label = drawLabel(node, theme);
                        if (labels.has(id)) labels.get(id).replaceWith(label);
                        else content.append(label);
                        labels.set(id, label);
                        position(item);
                    }
                    for (const {id, source, target, stroke, width, dash, title, reverse} of edges) {
                        const data = { stroke, weight: width, dash, title };
                        let item = cy.getElementById(id);
                        if (item.empty()) item = cy.add({group: 'edges', data: {id, source, target, ...data}});
                        else item.data(data);
                        item.toggleClass('reverse', reverse);
                    }
                });
                if (arrange) {
                    cy.layout({name: 'dagre', rankDir: 'TB', nodeSep: GAP, rankSep: GAP, fit: false}).run();
                    cy.nodes().forEach(item => {
                        points.set(item.id(), {...item.position()});
                        position(item);
                    });
                }
                viewport();
            },
            mark(id, name, enabled) { cy.getElementById(id).toggleClass(name, enabled); },
            focus(id) {
                const item = cy.getElementById(id);
                if (!item.empty()) {
                    cy.zoom(Math.max(0.9, cy.zoom()));
                    cy.center(item);
                }
            },
            fit() {
                if (cy.nodes().length) {
                    cy.fit(cy.elements(), 35);
                    if (cy.zoom() > 1.15) { cy.zoom(1.15); cy.center(); }
                }
            },
            zoom(factor) {
                cy.zoom({level: cy.zoom() * factor, renderedPosition: {x: cy.width() / 2, y: cy.height() / 2}});
            },
            resize() { cy.resize(); viewport(); },
            destroy() { cy.destroy(); canvas.remove(); labels.clear(); },
        };
    }

    function endpoint(center, bend, height) {
        const dx = bend.x - center.x, dy = bend.y - center.y;
        const t = Math.max(Math.abs(dx) / (WIDTH / 2 + 4), Math.abs(dy) / (height / 2 + 4));
        if (!t) return center;
        return {x: center.x + dx / t, y: center.y + dy / t};
    }

    // Keep parallel relationships individually selectable. Opposite directions share a lane set.
    function paths(edges, points, heights) {
        const lanes = new Map();
        for (const edge of edges) {
            const key = JSON.stringify([edge.source, edge.target].sort());
            if (!lanes.has(key)) lanes.set(key, []);
            lanes.get(key).push(edge);
        }
        const results = new Map();
        for (const group of lanes.values()) {
            group.forEach(({id, source, target, reverse}, i) => {
                const u = points.get(source), v = points.get(target);
                if (source === target) {
                    const top = u.y - heights.get(source) / 2 - 4;
                    const arc = top - 48 - 26 * i;
                    const sign = reverse ? -1 : 1;
                    results.set(id, 'M ' + (u.x - 25 * sign) + ' ' + top +
                        ' C ' + (u.x - 75 * sign) + ' ' + arc + ' ' + (u.x + 75 * sign) + ' ' +
                        arc + ' ' + (u.x + 25 * sign) + ' ' + top);
                    return;
                }
                const dx = v.x - u.x, dy = v.y - u.y;
                const bend = (source < target ? 1 : -1) * 42 * (i - (group.length - 1) / 2);
                const amount = bend / (Math.hypot(dx, dy) || 1);
                const mid = {x: (u.x + v.x) / 2 - dy * amount, y: (u.y + v.y) / 2 + dx * amount};
                const a = endpoint(u, mid, heights.get(source));
                const b = endpoint(v, mid, heights.get(target));
                const [first, last] = reverse ? [b, a] : [a, b];
                results.set(id, 'M ' + first.x + ' ' + first.y + ' Q ' + mid.x + ' ' +
                    mid.y + ' ' + last.x + ' ' + last.y);
            });
        }
        return results;
    }

    function svgDriver(container, layer, content, tap, theme) {
        const idPrefix = 'tapdb-arrow-' + (++serial) + '-';
        const shapes = new Map();
        let points, scale = 1, x = 0, y = 0;
        let origin = null;
        function viewport() {
            content.setAttribute('transform', 'translate(' + x + ' ' + y + ') scale(' + scale + ')');
        }
        // Panning starts on the empty canvas, leaving node and edge taps alone.
        Object.assign(layer.style, {touchAction: 'none', cursor: 'grab'});
        layer.addEventListener('pointerdown', event => {
            if (event.target !== layer || event.button !== 0 || origin) return;
            layer.setPointerCapture(event.pointerId);
            origin = {x: event.clientX - x, y: event.clientY - y, id: event.pointerId};
            layer.style.cursor = 'grabbing';
        });
        layer.addEventListener('pointermove', event => {
            if (origin?.id !== event.pointerId) return;
            x = event.clientX - origin.x;
            y = event.clientY - origin.y;
            viewport();
        });
        layer.addEventListener('lostpointercapture', event => {
            if (origin?.id !== event.pointerId) return;
            origin = null;
            layer.style.cursor = 'grab';
        });
        function center(point) {
            x = container.clientWidth / 2 - point.x * scale;
            y = container.clientHeight / 2 - point.y * scale;
            viewport();
        }
        function fit() {
            if (!shapes.size) return;
            const box = content.getBBox();
            scale = Math.max(0.01, Math.min(1.15, (container.clientWidth - 32) / box.width,
                (container.clientHeight - 32) / box.height));
            center({x: box.x + box.width / 2, y: box.y + box.height / 2});
        }
        function interactive(item, drawable, title, isNode) {
            const group = element('g', {role: 'button', tabindex: 0, 'aria-label': title, cursor: 'pointer'});
            group.append(element('title', {}, title), drawable);
            group.addEventListener('click', () => tap(item.id, isNode));
            group.addEventListener('keydown', e => {
                if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    tap(item.id, isNode);
                }
            });
            group.addEventListener('focus', () => {
                if (group.matches(':focus-visible') && points.has(item.id)) center(points.get(item.id));
            });
            shapes.set(item.id, {group, drawable, base: drawable.getAttribute('stroke-width'), isNode});
            content.append(group);
            return group;
        }
        return {
            update(nodes, edges, markers, positions) {
                points = positions;
                shapes.clear();
                const defs = element('defs');
                const arrows = new Map();
                content.replaceChildren(defs);
                const curves = paths(edges, points, new Map(nodes.map(n => [n.id, n.height])));
                for (const edge of edges) {
                    if (!arrows.has(edge.stroke)) {
                        const id = idPrefix + arrows.size;
                        const marker = element('marker', {
                            id, markerWidth: 12, markerHeight: 12, refX: 11, refY: 6,
                            orient: 'auto', markerUnits: 'userSpaceOnUse',
                        });
                        marker.append(element('path', {d: 'M0 1 L11 6 L0 11 Z', fill: edge.stroke}));
                        defs.append(marker);
                        arrows.set(edge.stroke, id);
                    }
                    const curve = element('path', {
                        d: curves.get(edge.id), stroke: edge.stroke, 'stroke-width': edge.width, fill: 'none',
                        'stroke-dasharray': {dashed: '8 5', dotted: '2 4', solid: 'none'}[edge.dash],
                        'marker-end': 'url(#' + arrows.get(edge.stroke) + ')',
                    });
                    const group = interactive(edge, curve, edge.title, false);
                    group.append(element('path', {
                        d: curves.get(edge.id), fill: 'none', stroke: 'transparent', 'stroke-width': 14,
                    }));
                }
                for (const node of nodes) {
                    const marker = markers.has(node.id);
                    const box = element('rect', {
                        x: -WIDTH / 2, y: -node.height / 2, width: WIDTH, height: node.height,
                        rx: 9, fill: theme.background, stroke: marker ? '#b45309' : '#94a3b8',
                        'stroke-width': marker ? 2.5 : 1.5, 'stroke-dasharray': marker ? '5 3' : 'none',
                    });
                    const group = interactive(node, box, node.title, true);
                    const point = points.get(node.id);
                    group.setAttribute('transform', 'translate(' + point.x + ' ' + point.y + ')');
                    group.append(drawLabel(node, theme));
                }
            },
            mark(id, name, enabled) {
                const shape = shapes.get(id);
                if (!shape) return;
                const {group, drawable, base, isNode} = shape;
                group.classList.toggle(name, enabled);
                if (name === 'selected') group.setAttribute('aria-pressed', String(enabled));
                const pulse = group.classList.contains('pulse');
                const active = pulse || group.classList.contains('selected');
                if (isNode) drawable.style.stroke = active ? theme.accent : '';
                drawable.setAttribute('stroke-width', Number(base) + (pulse ? 5 : active ? 2 : 0));
            },
            focus(id) {
                const shape = shapes.get(id);
                if (!shape) return;
                scale = Math.max(scale, 0.9);
                if (shape.isNode) center(points.get(id));
                else {
                    const box = shape.group.getBBox();
                    center({x: box.x + box.width / 2, y: box.y + box.height / 2});
                }
            },
            fit, resize: fit,
            zoom(factor) {
                const point = {x: (container.clientWidth / 2 - x) / scale,
                    y: (container.clientHeight / 2 - y) / scale};
                scale = Math.max(0.01, Math.min(3, scale * factor));
                center(point);
            },
            destroy() { shapes.clear(); },
        };
    }

    globalThis.TapDBGraphRenderers = Object.freeze({
        color,
        cytoscape(container, options) {
            if (typeof options.cytoscape !== 'function') throw new TypeError('Cytoscape is required');
            return scene(container, options, cyDriver);
        },
        svg(container, options) { return scene(container, options, svgDriver); },
    });
})();
