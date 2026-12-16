/**
 * Read-only TapDB explorer for an authorized, bounded graph. No transport,
 * database, global session or persistent browser state belongs here.
 */
(function () {
    'use strict';

    const mounts = new WeakMap();
    const PAGE = 20;

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = 'tdg-' + className;
        if (text != null) node.textContent = text;
        return node;
    }

    function button(text, fn, title) {
        const b = element('button', 'button', text);
        b.type = 'button';
        if (title) b.title = title;
        b.addEventListener('click', fn);
        return b;
    }

    function menu(title, items, change) {
        const label = element('label', 'field', title);
        const select = element('select');
        for (const [value, text] of items) select.add(new Option(text, value));
        select.addEventListener('change', () => change(select.value));
        label.append(select);
        return label;
    }

    function displayId(item) {
        return item.euid ?? item.foreign ?? item.name ?? item.type;
    }

    function caption(item) {
        if (item.source != null) return [item.type, item.euid || 'Display link'].join('  /  ');
        return [item.foreign, item.euid, item.name].filter((s, i, a) => s && a.indexOf(s) === i)
            .join('  /  ') || item.type;
    }

    // Only already-visible values are used here. The host may render a richer
    // inspector from those same fields. Opening the owning record is explicit.
    function describe(panel, item, model) {
        const edge = item.source != null;
        const fields = element('dl', 'fields');
        const field = (key, value) => {
            if (value == null || value === '') return;
            fields.append(element('dt', '', key), element('dd', '', String(value)));
        };
        panel.append(element('span', 'kicker', edge
            ? (item.euid ? 'Lineage' : 'Display link')
            : (item.foreign ? 'External reference' : 'Object')));
        if (item.foreign) {
            panel.append(element('h3', 'identity', item.foreign));
            field('Issuer', item.issuer);
            field('Local ref', item.euid);
        } else {
            panel.append(element('h3', 'identity', displayId(item)));
        }
        field('Owner', item.owner);
        if (edge) {
            field('Relation', item.type);
            for (const [key, id] of [['Parent', item.source], ['Child', item.target]]) {
                const endpoint = model.byId.get(id);
                field(item.projected ? (key === 'Parent' ? 'From' : 'To') : key,
                    [endpoint.owner, displayId(endpoint)].filter(Boolean).join(' / '));
            }
            if (!item.euid) field('Local assertion', item.raw.lineage_euid);
            field('Evidence', item.raw.presentation?.assertion_provenance ?? item.raw.assertion_provenance);
        } else {
            if (item.name !== item.euid) field('Name', item.name);
            field('Type', item.type);
            field('Subtype', item.subtype);
            field('Version', item.raw.version);
            for (const ref of item.referenceIds || []) field('Local ref', [ref.owner, ref.euid].filter(Boolean).join(' / '));
        }
        field(edge ? 'Asserted' : 'Created', item.created || 'Current only');
        field('Revision', item.raw.record_revision);
        panel.append(fields);
        const details = element('details', 'raw');
        details.append(element('summary', '', 'Snapshot fields'));
        details.addEventListener('toggle', () => {
            if (details.open && !details.querySelector('pre')) {
                details.append(element('pre', '', JSON.stringify(item.raw, null, 2)));
            }
        });
        panel.append(details);
    }

    // Each list materializes one bounded page of buttons, even in dense views.
    function pageOf(container, rows, offset, render, move) {
        const fragment = document.createDocumentFragment();
        for (const row of rows.slice(offset, offset + PAGE)) fragment.append(render(row));
        if (rows.length > PAGE) {
            const nav = element('div', 'row');
            const back = button('Previous', () => move(offset - PAGE));
            const next = button('Next', () => move(offset + PAGE));
            back.disabled = offset === 0;
            next.disabled = offset + PAGE >= rows.length;
            nav.append(back, element('span', 'muted', (offset + 1) + '–' +
                Math.min(offset + PAGE, rows.length) + ' of ' + rows.length), next);
            fragment.append(nav);
        }
        container.replaceChildren(fragment);
    }

    function mount(container, snapshot, options = {}) {
        if (!(container instanceof Element)) throw new TypeError('Provide a graph container.');
        mounts.get(container)?.destroy();
        const M = globalThis.TapDBGraphModel;
        const R = globalThis.TapDBGraphRenderers;
        const model = M.normalize(snapshot);
        const issues = M.warnings(snapshot, model);
        const clock = M.timeline(model);
        const current = new Set(clock.current);
        const when = new Map();
        clock.events.forEach((event, index) => event.ids.forEach(id => when.set(id, index + 1)));
        const markers = new Set(issues.map(issue => issue.nodeId).filter(id => id != null));
        const renderer = options.renderer ?? R.cytoscape;
        if (options.intervalMs != null && !(Number.isFinite(options.intervalMs) && options.intervalMs > 0)) {
            throw new RangeError('Specify a positive playback interval in milliseconds.');
        }
        const defaultId = options.root ?? model.nodes[0]?.id ?? null;
        if (defaultId !== null && !model.parents.has(defaultId) && !model.nodes.some(n => n.id === defaultId)) {
            throw new RangeError('The root must be a loaded node.');
        }
        const preferences = local => M.settings({
            organization: options.organization, host: options.host,
            saved: options.saved, local,
        });
        let local = {};
        let view = preferences(local);
        if (view.layout === 'preset' && typeof options.positions !== 'function') {
            throw new Error('Preset layout requires host positions.');
        }
        const wrapper = element('section', 'browser');
        wrapper.setAttribute('aria-label', 'Read-only graph browser');
        const theme = {accent: '#006c67', foreground: '#192f43', background: '#ffffff', ...options.theme};
        for (const key of ['accent', 'foreground', 'background']) {
            if (!CSS.supports('color', theme[key])) throw new TypeError('Invalid theme color for ' + key);
            wrapper.style.setProperty('--tdg-' + key, theme[key]);
        }
        const toolbar = element('div', 'toolbar');
        const status = element('div', 'status');
        status.setAttribute('role', 'status');
        const counts = element('span', 'counts');
        const grid = element('div', 'grid');
        const stage = element('div', 'stage');
        const drawing = element('div', 'drawing');
        drawing.setAttribute('aria-label', 'Lineage diagram. Use Loaded records for keyboard selection.');
        const legend = element('div', 'legend');
        const side = element('aside', 'side');
        const inspector = element('div', 'inspector');
        const records = element('div', 'records');
        const search = element('input', 'search');
        search.type = 'search';
        search.placeholder = 'Find a loaded object or edge';
        search.setAttribute('aria-label', search.placeholder);
        const groupList = element('div', 'groups');
        const timeline = element('div', 'timeline');
        const unsupported = element('div', 'note');
        const traceLog = element('div', 'trace');
        const notices = element('details', 'warnings');
        const currentList = element('details', 'current');
        const hidden = new Set();
        const collapsed = new Set();
        let active = defaultId;
        let cursor = clock.events.length + 1;
        let playing = null;
        let waveTimer = null;
        let destroyed = false;
        let frame;
        let visibleNodes, visibleEdges, groups, byGroup, listedGroup = null, offset = 0;
        let adapter;
        const header = element('div', 'row');
        header.append(element('strong', 'kicker', 'Loaded records'), counts);
        const readout = element('div', 'row');
        const fit = button('Fit', () => adapter.fit());
        const smaller = button('−', () => adapter.zoom(0.8), 'Zoom out');
        const larger = button('+', () => adapter.zoom(1.25), 'Zoom in');
        smaller.setAttribute('aria-label', 'Zoom out');
        larger.setAttribute('aria-label', 'Zoom in');
        const layoutOptions = [['dagre', 'Hierarchy'], ['service', 'Service'], ['timeline', 'Timeline']];
        if (options.positions) layoutOptions.push(['preset', 'Host positions']);
        const layout = menu('Layout', layoutOptions, value => change({layout: value}));
        const arrows = menu('Arrows', [['parent_to_child', 'Parent → child'], ['child_to_parent', 'Child → parent']],
            value => change({arrow_direction: value}));
        const colors = menu('Color by', [['relationship', 'Relationship'], ['owner', 'Owner']],
            value => change({edge_color: value}));
        const parents = button('Parents', () => trace(active, 'parents'));
        const children = button('Children', () => trace(active, 'children'));
        const resetButton = button(options.saved ? 'Reset to saved' : 'Reset view', reset);
        const open = button('Open', () => {
            const selected = presented.get(active);
            if (canOpen(selected)) options.onOpen(selected);
        });
        const hide = button('Hide', () => {
            if (active == null) return;
            hidden.add(active);
            active = null;
            redraw();
        });
        const reveal = button('Show hidden', () => { hidden.clear(); redraw(); });
        const limits = [['Up', 'parents'], ['Down', 'children']].map(([label, direction]) => {
            const control = menu(label, [['all', 'All'], ...[0, 1, 2, 3, 4, 5, 10, 32].map(v => [String(v), String(v)])],
                () => redraw());
            control.title = 'Loaded ' + direction + ' from the root';
            return control;
        });
        const range = element('input', 'range');
        range.type = 'range';
        range.min = '0';
        range.max = String(clock.events.length);
        range.setAttribute('aria-label', 'Recorded event');
        const play = button('Play', () => playing === null ? start() : pause());
        const back = button('Back', () => step(cursor - 1));
        const next = button('Step', () => step(cursor + 1));
        const time = element('output', 'time');
        range.addEventListener('input', () => step(Number(range.value)));
        search.addEventListener('input', () => { offset = 0; list(); });
        toolbar.append(layout, arrows, colors, ...limits, resetButton);
        readout.append(parents, children, open, hide, reveal, fit, smaller, larger);
        stage.append(readout, drawing, legend, timeline, currentList, traceLog);
        side.append(inspector, header, search, groupList, records);
        grid.append(stage, side);
        timeline.append(play, back, next, range, time);
        wrapper.append(toolbar, unsupported, notices, grid, status);
        container.replaceChildren(wrapper);
        const reduced = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        function canOpen(item) {
            return Boolean(item?.euid && !item.projected && !item.stopped && typeof options.onOpen === 'function');
        }
        function say(message) { status.textContent = message; }
        let presented = new Map();
        function displaySelection() {
            const selected = presented.get(active) ?? model.byId.get(active);
            const visible = visibleNodes.has(active) || visibleEdges.has(active);
            parents.disabled = children.disabled = !visibleNodes.has(active) || selected?.stopped;
            open.hidden = !canOpen(selected) || !visible;
            hide.disabled = !visible;
            inspector.replaceChildren();
            if (!selected || !visible) {
                inspector.append(element('p', 'muted', selected ? 'Selection outside this frame.' : 'Select a loaded record.'));
                return;
            }
            (options.inspector ?? describe)(inspector, selected, model);
        }
        function select(id, focus = false) {
            if (destroyed || !(visibleNodes.has(id) || visibleEdges.has(id))) return false;
            pause();
            cancelTrace();
            active = id;
            adapter.select(id);
            displaySelection();
            if (focus) adapter.focus(id);
            for (const entry of records.querySelectorAll('button[data-id]')) {
                entry.setAttribute('aria-pressed', String(entry.dataset.id === active));
            }
            say('Selected ' + caption(model.byId.get(id)));
            options.onSelect?.(presented.get(id));
            return true;
        }
        function change(fields) {
            Object.assign(local, fields);
            view = preferences(local);
            redraw();
        }

        function cancelTrace() {
            clearTimeout(waveTimer);
            waveTimer = null;
            traceLog.replaceChildren();
            adapter.pulse([], []);
        }
        function trace(id, direction) {
            if (destroyed || !visibleNodes.has(id)) return [];
            if (active !== id) select(id);
            pause();
            cancelTrace();
            const levels = M.waves(model, id, direction, visibleNodes, visibleEdges);
            const walk = element('ol', 'levels');
            for (const level of levels) {
                walk.append(element('li', '', level.nodes.map(key => caption(model.byId.get(key))).join(', ')
                    + ' · ' + level.edges.length + ' links'));
            }
            traceLog.append(element('strong', 'kicker', 'Visible ' + direction), walk);
            let index = 0;
            const nodes = new Set([id]), edges = new Set();
            function advance() {
                const stop = reduced() ? levels.length : Math.min(index + 1, levels.length);
                while (index < stop) {
                    const level = levels[index++];
                    level.nodes.forEach(key => nodes.add(key));
                    level.edges.forEach(key => edges.add(key));
                }
                adapter.pulse(Array.from(nodes), Array.from(edges));
                if (index < levels.length) waveTimer = setTimeout(advance, 320);
            }
            advance();
            say(levels.length ? levels.length + ' visible levels of ' + direction : 'No further visible ' + direction);
            return levels;
        }
        function neighborhood(id) {
            if (destroyed || !visibleNodes.has(id) || model.byId.get(id).stopped || !select(id)) return;
            pause();
            const nodes = new Set([id]), edges = new Set();
            for (const edge of [...model.parents.get(id), ...model.children.get(id)]) {
                if (!visibleEdges.has(edge.id)) continue;
                nodes.add(edge.source);
                nodes.add(edge.target);
                edges.add(edge.id);
            }
            adapter.pulse(Array.from(nodes), Array.from(edges));
            say('Local neighborhood · ' + edges.size + ' visible links');
        }

        function recordButton(item) {
            const b = button([item.owner, caption(item)].filter(Boolean).join(' · '), () => select(item.id, true));
            b.dataset.id = item.id;
            b.setAttribute('aria-pressed', String(active === item.id));
            return b;
        }
        function list() {
            let rows = listedGroup ? byGroup.get(listedGroup)?.edges.map(id => model.byId.get(id)) : null;
            if (!rows) rows = frame.nodes.concat(frame.edges);
            const term = search.value.trim().toLowerCase();
            if (term) rows = rows.filter(item => [item.owner, caption(item), item.type, item.issuer, item.subtype]
                .some(s => s && s.toLowerCase().includes(term)));
            if (offset >= rows.length) offset = 0;
            pageOf(records, rows, offset, recordButton, start => { offset = start; list(); });
            if (listedGroup) records.prepend(button('All records', () => {
                listedGroup = null;
                offset = 0;
                list();
            }));
            if (!rows.length) records.append(element('p', 'muted', 'No visible matches.'));
        }
        let groupOffset = 0;
        function showGroups() {
            if (groupOffset >= groups.length) groupOffset = 0;
            pageOf(groupList, groups, groupOffset, group => {
                const row = element('div', 'group');
                const closed = collapsed.has(group.key);
                const toggle = button(closed ? 'Expand' : 'Collapse', () => {
                    if (closed) collapsed.delete(group.key);
                    else collapsed.add(group.key);
                    redraw();
                });
                toggle.setAttribute('aria-expanded', String(!closed));
                const names = [group.owner, group.type, group.edges.length + ' loaded'].filter(Boolean);
                const inspect = button(names.join(' · '), () => {
                    collapsed.delete(group.key);
                    listedGroup = group.key;
                    search.value = '';
                    offset = 0;
                    redraw();
                }, 'List individual relationships');
                row.append(inspect, toggle);
                return row;
            }, start => { groupOffset = start; showGroups(); });
        }
        function showLegend() {
            legend.replaceChildren();
            if (options.legend) {
                options.legend(legend, frame);
                return;
            }
            const used = new Set();
            for (const edge of frame.edges) {
                const key = view.edge_color === 'owner' ? edge.owner : edge.type;
                const custom = options.edgeStyle?.(edge);
                const color = custom?.color ?? R.color(key);
                const dash = custom?.dash ?? (edge.cross ? 'dashed' : 'solid');
                const title = [key || 'Unspecified', edge.cross ? 'cross-service' : 'local'].join(' · ');
                const combination = JSON.stringify([title, color, dash]);
                if (used.has(combination)) continue;
                used.add(combination);
                const entry = element('span', 'key', title);
                entry.style.borderInlineStart = '3px ' + dash + ' ' + color;
                legend.append(entry);
            }
            if (markers.size) legend.append(element('span', 'key', '!  Incomplete branch'));
        }
        function redraw() {
            if (destroyed) return;
            cancelTrace();
            layout.lastElementChild.value = view.layout;
            colors.lastElementChild.value = view.edge_color;
            arrows.lastElementChild.value = view.arrow_direction;
            reveal.disabled = !hidden.size;
            const latest = cursor > clock.events.length;
            const available = id => !hidden.has(id) && (latest || when.get(id) <= cursor);
            visibleNodes = new Set(model.nodes.filter(n => available(n.id)).map(n => n.id));
            visibleEdges = new Set(model.edges.filter(e => available(e.id) &&
                visibleNodes.has(e.source) && visibleNodes.has(e.target)).map(e => e.id));
            groups = M.groups(model, visibleEdges);
            byGroup = new Map(groups.map(g => [g.key, g]));
            const badges = new Map();
            for (const group of groups) {
                if (!collapsed.has(group.key)) continue;
                const anchor = group.sources.length === 1 ? group.sources[0] : group.targets[0];
                badges.set(anchor, (badges.get(anchor) || 0) + group.edges.length);
                group.edges.forEach(id => visibleEdges.delete(id));
            }
            const bounds = limits.map(menu => menu.lastElementChild.value);
            if (bounds.some(bound => bound !== 'all')) {
                const reachable = new Set(visibleNodes.has(defaultId) ? [defaultId] : []);
                const links = new Set();
                for (const [index, direction] of ['parents', 'children'].entries()) {
                    const levels = M.waves(model, defaultId, direction, visibleNodes, visibleEdges);
                    const depth = bounds[index] === 'all' ? levels.length : Number(bounds[index]);
                    for (const level of levels.slice(0, depth)) {
                        level.nodes.forEach(id => reachable.add(id));
                        level.edges.forEach(id => links.add(id));
                    }
                }
                visibleNodes = reachable;
                visibleEdges = links;
                groups = groups.filter(g => g.edges.every(id => visibleEdges.has(id)) ||
                    (collapsed.has(g.key) && [...g.sources, ...g.targets].some(id => visibleNodes.has(id))));
                byGroup = new Map(groups.map(g => [g.key, g]));
            }
            if (!byGroup.has(listedGroup) || collapsed.has(listedGroup)) listedGroup = null;
            // A dated target can predate the reference that points at it. A
            // hidden, collapsed or future assertion cannot label that target.
            const nodes = model.nodes.filter(n => visibleNodes.has(n.id)).map(n => {
                const references = new Map();
                for (const edge of model.parents.get(n.id)) {
                    if (!edge.reference || !visibleEdges.has(edge.id)) continue;
                    references.set(JSON.stringify(edge.reference), edge.reference);
                }
                return {...n, referenceIds: Array.from(references.values()),
                    currentOnly: current.has(n.id), groupCount: badges.get(n.id) ?? 0};
            });
            const edges = model.edges.filter(e => visibleEdges.has(e.id));
            presented = new Map(nodes.concat(edges).map(item => [item.id, item]));
            frame = {nodes, edges, settings: view, markers, root: defaultId,
                selected: visibleNodes.has(active) || visibleEdges.has(active) ? active : null};
            adapter.update(frame);
            counts.textContent = nodes.length + '/' + model.nodes.length + ' objects · ' +
                edges.length + '/' + model.edges.length + ' links visible / loaded';
            showLegend();
            showGroups();
            displaySelection();
            list();
            range.value = String(Math.min(cursor, clock.events.length));
            time.textContent = latest ? 'Current snapshot' : cursor
                ? cursor + ' / ' + clock.events.length + ' · ' + model.byId.get(clock.events[cursor - 1].ids[0]).created
                : 'Before recorded events';
            next.disabled = cursor >= clock.events.length;
            back.disabled = cursor === 0;
            timeline.hidden = clock.events.length === 0;
            unsupported.textContent = view.unsupported.length ? 'Unsupported settings · ' + view.unsupported.join(', ') : '';
            unsupported.hidden = !view.unsupported.length;
            say(counts.textContent);
        }

        function pause() {
            clearInterval(playing);
            playing = null;
            play.textContent = 'Play';
        }
        function step(index) {
            pause();
            cursor = Math.min(clock.events.length, Math.max(0, index));
            redraw();
        }
        function start() {
            if (!clock.events.length || destroyed) return;
            if (cursor >= clock.events.length) step(0);
            play.textContent = 'Pause';
            playing = setInterval(() => {
                cursor++;
                redraw();
                if (cursor >= clock.events.length) pause();
            }, options.intervalMs ?? 900);
        }
        function now() {
            pause();
            cursor = clock.events.length + 1;
            redraw();
        }
        function reset() {
            local = {};
            view = preferences(local);
            active = defaultId;
            hidden.clear();
            collapsed.clear();
            for (const control of limits) control.lastElementChild.value = 'all';
            search.value = '';
            listedGroup = null;
            offset = groupOffset = 0;
            now();
            adapter.fit?.();
        }
        function inspectLoaded(id) {
            if (id == null) return;
            if (!visibleNodes.has(id) && !visibleEdges.has(id)) {
                const item = model.byId.get(id);
                if (!item) return;
                hidden.delete(id);
                hidden.delete(item.source);
                hidden.delete(item.target);
                collapsed.clear();
                for (const control of limits) control.lastElementChild.value = 'all';
                now();
            }
            select(id, true);
        }
        function evidenceList(target, title, rows, make) {
            if (!rows.length) { target.hidden = true; return; }
            const body = element('div', 'choices');
            target.append(element('summary', '', title), body);
            const draw = start => pageOf(body, rows, start, make, draw);
            draw(0);
        }
        evidenceList(notices, 'Incomplete graph · ' + issues.length + ' notices', issues, issue => {
            const id = issue.nodeId ?? issue.edgeId;
            return id != null ? button(issue.reason, () => inspectLoaded(id)) : element('p', 'reason', issue.reason);
        });
        notices.open = issues.length > 0;
        evidenceList(currentList, 'Current only · ' + current.size + ' undated records, excluded from replay',
            Array.from(current), id => button(caption(model.byId.get(id)), () => inspectLoaded(id)));
        timeline.append(button('Current', now));
        wrapper.addEventListener('keydown', event => {
            if (event.defaultPrevented || event.target.closest('input, textarea, select, [contenteditable]')) return;
            if (event.key === 'Escape') {
                pause();
                cancelTrace();
            } else if (options.onKey) options.onKey(event, api);
        });
        function destroy() {
            if (destroyed) return;
            destroyed = true;
            pause();
            clearTimeout(waveTimer);
            adapter?.destroy();
            wrapper.remove();
            mounts.delete(container);
        }
        const api = Object.freeze({select, trace, neighborhood, reset, destroy, pause, step, now});
        try {
            adapter = renderer(drawing, {cytoscape: globalThis.cytoscape, ...options, model, theme, timeline: clock,
                onSelect: select, onTrace: trace, onNeighborhood: neighborhood});
            fit.hidden = !adapter.fit;
            larger.hidden = smaller.hidden = !adapter.zoom;
            options.toolbar?.(toolbar, api);
            now();
            mounts.set(container, api);
            return api;
        } catch (error) {
            destroy();
            throw error;
        }
    }
    globalThis.TapDBGraphBrowser = Object.freeze({mount});
})();
