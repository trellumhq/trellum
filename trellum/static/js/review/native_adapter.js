    /* Fixed native-preview adapter for the shared framework review UI.
     * No HTTP, storage authority, executable messages or review server.
     * The parent host owns the fixed viewport review bar and AI conversation;
     * this frame keeps the exact framework element highlighter, Chart.js point/
     * range targeting, inline comment popover, and numbered element pins. */
    if (window.parent === window) {
        root.style.display = 'none';
        root.inert = true;
        return;
    }

    var connected = false, port = null, timer = null, focusTargets = [];
    // Hide the in-frame bar/panel/endbar (parent renders the viewport-fixed dock
    // and AI chat overlay); keep hover highlight, lasso, inline popover & pins.
    [bar, panel, endbar].forEach(function (node) {
        node.style.setProperty('display', 'none', 'important');
        node.inert = true;
    });
    root.style.display = 'none';
    root.inert = true;

    function snapshot() {
        var controls = [];
        document.querySelectorAll('.fw-container select, .fw-container input').forEach(function (control, index) {
            if (index >= 128 || control.type === 'password' || control.type === 'file') return;
            controls.push({ index: index, value: control.multiple ? Array.from(control.selectedOptions).slice(0, 500).map(function (o) { return o.value.slice(0, 256); }) : control.value.slice(0, 256) });
        });
        var tables = [];
        var comps = window._reportData && window._reportData.components ? window._reportData.components : {};
        Object.keys(comps).forEach(function (id) {
            if (tables.length >= 100 || comps[id].type !== 'table') return;
            var table = document.getElementById(id), tstate = table && table._fwTableState;
            if (tstate) tables.push({ id: id, column: tstate.sortCol, direction: tstate.sortDir });
        });
        return { tables: tables, scroll: Math.min(1000000, Math.max(0, window.scrollY)), controls: controls };
    }
    function send(type, value) { if (port) port.postMessage({ type: type, value: value }); }
    function changed() { clearTimeout(timer); timer = setTimeout(function () { send('state', snapshot()); }, 200); }

    function currentFilters() {
        var filters = window._fwFilterEngine && window._fwFilterEngine._state;
        if (!filters) return {};
        try {
            var encoded = JSON.stringify(filters);
            return encoded.length <= 8192 ? JSON.parse(encoded) : {};
        } catch (e) { return {}; }
    }

    function findCapturableCanvas(el) {
        if (!el || !window._reportData || !window._reportData.components) return null;
        if (el.classList && el.classList.contains('fw-section')) return null;
        var list = el.tagName === 'CANVAS' ? [el] : Array.from(el.querySelectorAll('canvas'));
        var visible = list.filter(function (c) {
            if (!c.id || c.width <= 0 || c.height <= 0 || c.getClientRects().length === 0) return false;
            return !!((window._chartInstances && window._chartInstances[c.id]) || (window.Chart && Chart.getChart(c)));
        });
        return visible.length === 1 ? visible[0] : null;
    }

    function opaqueBackground(node) {
        var cur = node;
        while (cur && cur.nodeType === 1) {
            var bg = getComputedStyle(cur).backgroundColor;
            if (bg && bg !== 'transparent' && bg !== 'rgba(0, 0, 0, 0)') return bg;
            cur = cur.parentElement;
        }
        return '#161b22';
    }

    function captureChartCanvas(canvas) {
        if (!canvas || !canvas.isConnected || canvas.getClientRects().length === 0) {
            return { ok: false, error: 'Choose a visible chart to capture as analysis evidence.' };
        }
        var chart = (window._chartInstances && window._chartInstances[canvas.id]) || (window.Chart && Chart.getChart(canvas));
        if (!chart) {
            return { ok: false, error: 'Only rendered charts can be captured from a private report draft.' };
        }
        try {
            if (chart.stop) chart.stop();
            if (chart.update) chart.update('none');
        } catch (e) {}
        var w = canvas.width | 0, h = canvas.height | 0;
        if (w <= 0 || h <= 0) {
            return { ok: false, error: 'The chart has not finished rendering yet.' };
        }
        if (w > 4096 || h > 4096 || w * h > 16000000) {
            return { ok: false, error: 'The chart exceeds the maximum capture dimensions.' };
        }
        var pad = 24;
        var out = document.createElement('canvas');
        out.width = Math.min(4096, w + pad * 2);
        out.height = Math.min(4096, h + pad * 2);
        if (out.width * out.height > 16000000) {
            out.width = w; out.height = h; pad = 0;
        }
        var ctx2d = out.getContext('2d');
        if (!ctx2d) {
            return { ok: false, error: 'Canvas capture is unavailable in this browser.' };
        }
        ctx2d.fillStyle = opaqueBackground(canvas.closest('.fw-panel, .fw-card, .fw-section') || canvas);
        ctx2d.fillRect(0, 0, out.width, out.height);
        try {
            ctx2d.drawImage(canvas, pad, pad, out.width - pad * 2, out.height - pad * 2);
            var url = out.toDataURL('image/png');
            var prefix = 'data:image/png;base64,';
            if (url.indexOf(prefix) !== 0) return { ok: false, error: 'Chart capture did not produce a PNG image.' };
            var b64 = url.slice(prefix.length);
            if (!b64 || b64.length > 1400000) {
                return { ok: false, error: 'The captured chart PNG exceeds the 1 MiB evidence limit.' };
            }
            var comp = (window._reportData && window._reportData.components && window._reportData.components[canvas.id]) || {};
            var compTitle = comp.title || '';
            if (!compTitle) {
                var wrap = canvas.closest('.fw-chart-container');
                var prev = wrap && wrap.previousElementSibling;
                if (prev && prev.classList.contains('fw-chart-head')) prev = prev.querySelector('.fw-chart-title');
                if (prev && prev.textContent) compTitle = prev.textContent.trim();
            }
            return {
                ok: true,
                component_id: String(canvas.id).slice(0, 128),
                component_title: String(compTitle).slice(0, 200),
                filters: currentFilters(),
                captured_at: new Date().toISOString(),
                image_base64: b64
            };
        } catch (err) {
            return { ok: false, error: 'Chart canvas could not be exported as PNG.' };
        }
    }

    function serializeQueue() {
        var filters = currentFilters();
        return state.items.slice(0, 16).map(function (it) {
            var comp = it.component || {};
            var sec = it.section || {};
            return {
                n: it.n,
                prompt: String(it.prompt || '').slice(0, 2000),
                selector: String(it.selector || '').slice(0, 500),
                kind: String(comp.kind || 'Section').slice(0, 80),
                id: String(comp.id || sec.id || '').slice(0, 200),
                title: String(comp.title || sec.title || comp.kind || 'Section').slice(0, 200),
                section: sec.title ? String(sec.title).slice(0, 200) : '',
                data: it.data || null,
                filters: filters
            };
        });
    }

    // Bridge framework review hooks to the parent MessageChannel.
    persistQueue = function () {
        if (connected) send('queue_sync', serializeQueue());
    };
    function setPanel(open) {
        if (connected && open) send('open_queue', true);
    }
    function doSend() {
        if (!connected || !state.items.length) return;
        var items = serializeQueue();
        setSelecting(false);
        send('queue_send', items);
    }

    function clearFocusTargets() {
        focusTargets.forEach(function (item) {
            if (item.before === null) item.node.removeAttribute('tabindex');
            else item.node.setAttribute('tabindex', item.before);
        });
        focusTargets = [];
    }

    setSelecting = function (on) {
        clearFocusTargets();
        if (on) {
            var isAnalysis = !!(document.body && document.body.getAttribute('data-content-kind') === 'analysis');
            var focusSel = isAnalysis
                ? 'h1,h2,h3,h4,h5,h6,[data-fw-kind],.fw-kpi-card,.fw-section'
                : '.fw-kpi-card, [data-fw-kind], .fw-section';
            Array.from(document.querySelectorAll(focusSel))
                .filter(function (node) { return node.getClientRects().length > 0; })
                .slice(0, 512)
                .forEach(function (node) {
                    focusTargets.push({ node: node, before: node.getAttribute('tabindex') });
                    node.tabIndex = 0;
                });
        }
        state.selecting = !!on;
        $('fwrvSelect').classList.toggle('on', state.selecting);
        document.body.classList.toggle('fwrv-selecting', state.selecting);
        if (!state.selecting) {
            hl.style.display = 'none';
            lasso.style.display = 'none';
            state.target = null;
            state.drag = null;
            state.suppressClick = false;
            hidePop();
        }
        send('selecting', state.selecting);
        if (state.selecting && focusTargets.length) focusTargets[0].node.focus({ preventScroll: true });
    };

    document.addEventListener('focusin', function (event) {
        if (!state.selecting || pop.style.display === 'block') return;
        if (!focusTargets.some(function (item) { return item.node === event.target; })) return;
        var t = identify(event.target);
        if (!t) return;
        state.target = t;
        var r = docRect(t.el);
        hl.style.display = 'block';
        hl.style.top = (r.top - 3) + 'px';
        hl.style.left = (r.left - 3) + 'px';
        hl.style.width = (r.w + 6) + 'px';
        hl.style.height = (r.h + 6) + 'px';
        hlLbl.textContent = '';
        hlLbl.style.display = 'none';
    });

    function restore(value) {
        if (!value || !Array.isArray(value.controls) || value.controls.length > 128) return;
        var controls = document.querySelectorAll('.fw-container select, .fw-container input');
        value.controls.forEach(function (item) {
            var control = controls[item.index]; if (!control) return;
            if (control.tagName === 'SELECT' && control._fwSlimSelect) {
                var selected = Array.isArray(item.value) ? item.value : [item.value];
                if (selected.length <= 500 && selected.every(function (v) { return typeof v === 'string' && v.length <= 256 && Array.from(control.options).some(function (o) { return o.value === v; }); })) control._fwSlimSelect.setSelected(selected);
            } else if (typeof item.value === 'string' && item.value.length <= 256 && ['search', 'date', 'text'].indexOf(control.type) >= 0) {
                control.value = item.value; control.dispatchEvent(new Event('input', { bubbles: true })); control.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });
        var componentsMap = window._reportData && window._reportData.components ? window._reportData.components : {};
        if (Array.isArray(value.tables) && value.tables.length <= 100) value.tables.forEach(function (saved) {
            if (typeof saved.id !== 'string' || !Number.isInteger(saved.column) || saved.column < 0 || saved.column > 127 || [1, -1].indexOf(saved.direction) < 0) return;
            var component = componentsMap[saved.id], table = document.getElementById(saved.id);
            if (!component || component.type !== 'table' || !table) return;
            for (var i = 0; i < 2; i++) {
                var tstate = table._fwTableState;
                if (tstate && tstate.sortCol === saved.column && tstate.sortDir === saved.direction) break;
                var header = table.querySelector('th[data-col-idx="' + saved.column + '"]'); if (header) header.click();
            }
        });
        if (typeof value.scroll === 'number' && isFinite(value.scroll)) requestAnimationFrame(function () { window.scrollTo(0, Math.max(0, Math.min(1000000, value.scroll))); });
    }

    var captureBtn = document.createElement('button');
    captureBtn.type = 'button';
    captureBtn.className = 'fwrv-b';
    captureBtn.id = 'fwrvPopCapture';
    captureBtn.textContent = 'Use as analysis evidence';
    captureBtn.title = 'Attach this chart and optional note as analysis evidence without sending yet';
    captureBtn.style.display = 'none';
    var popRow = pop && pop.querySelector('.fwrv-row');
    if (popRow) popRow.appendChild(captureBtn);

    var origShowPop = showPop;
    showPop = function (t, cx, cy, data) {
        origShowPop(t, cx, cy, data);
        var canvas = findCapturableCanvas(t && t.el);
        captureBtn.style.display = (connected && canvas) ? '' : 'none';
        captureBtn._captureCanvas = canvas;
        if (typeof pop._reposition === 'function') pop._reposition();
    };

    captureBtn.addEventListener('click', function () {
        var canvas = captureBtn._captureCanvas || findCapturableCanvas(pop._target && pop._target.el);
        var res = captureChartCanvas(canvas);
        if (!res.ok) {
            send('chart_captured', { ok: false, error: res.error });
            return;
        }
        res.note = (popText && typeof popText.value === 'string' ? popText.value.trim() : '').slice(0, 1000);
        send('chart_captured', res);
        hidePop();
        setSelecting(false);
    });

    function syncQueueFromHost(items) {
        if (!Array.isArray(items)) return;
        state.items = items.slice(0, 16).map(function (it, idx) {
            var n = Number.isInteger(it.n) ? it.n : idx + 1;
            return {
                n: n,
                prompt: String(it.prompt || ''),
                selector: String(it.selector || ''),
                tag: '',
                text: '',
                section: it.section ? { id: '', title: String(it.section) } : null,
                component: it.kind && it.kind !== 'Section' ? { id: String(it.id || ''), kind: String(it.kind), title: String(it.title || '') } : null,
                data: it.data || null
            };
        });
        state.nextN = state.items.reduce(function (m, it) { return Math.max(m, it.n + 1); }, 1);
        render();
    }

    // Keyboard activation (Enter/Space on focused target) sends direct selection
    // to the parent composer while pointer clicks open the inline framework popover.
    document.addEventListener('keydown', function (event) {
        if (!state.selecting || pop.style.display === 'block') return;
        if ((event.key === 'Enter' || event.key === ' ') && focusTargets.some(function (item) { return item.node === event.target; })) {
            var target = identify(event.target);
            if (!target) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            var bounds = target.el.getBoundingClientRect();
            var canvas = findCapturableCanvas(target.el);
            send('selection', {
                id: target.id.slice(0, 200),
                kind: String(target.kind).slice(0, 80),
                title: target.title.slice(0, 200),
                selector: target.selector.slice(0, 500),
                position: { x: Math.max(0, Math.min(1, (bounds.left + bounds.width / 2) / innerWidth)) },
                filters: currentFilters(),
                capturable: !!canvas,
                canvas_id: canvas ? canvas.id.slice(0, 128) : ''
            });
            setSelecting(false);
        }
    }, true);

    window.addEventListener('message', function (event) {
        if (connected || event.source !== window.parent || !event.data || event.data.type !== 'fw-native-connect' || event.data.version !== 1 || event.ports.length !== 1) return;
        connected = true; port = event.ports[0];
        root.style.display = '';
        root.inert = false;
        port.onmessage = function (message) {
            var d = message.data || {};
            if (d.type === 'select' && typeof d.value === 'boolean') setSelecting(d.value);
            else if (d.type === 'restore') restore(d.value);
            else if (d.type === 'queue_sync') syncQueueFromHost(d.value);
            else if (d.type === 'capture_chart' && typeof d.nonce === 'string' && d.nonce.length <= 128) {
                var el = typeof d.targetId === 'string' && d.targetId ? document.getElementById(d.targetId) : null;
                var canvas = findCapturableCanvas(el) || el;
                var res = captureChartCanvas(canvas);
                send('chart_captured', Object.assign({ nonce: d.nonce }, res));
            }
        };
        port.start(); send('ready', { version: 1 });
    });

    document.addEventListener('click', function (event) {
        var ext = event.target && event.target.closest && event.target.closest('a[href]:not([href^="#"])');
        if (ext) { event.preventDefault(); event.stopPropagation(); }
    }, true);

    function controlChanged() { Promise.resolve().then(function () { send('state', snapshot()); }); }
    document.addEventListener('input', controlChanged, true);
    document.addEventListener('change', controlChanged, true);
    document.addEventListener('click', function (event) { if (!state.selecting && event.target.closest('th[data-col-idx]')) controlChanged(); });
    window.addEventListener('scroll', changed, { passive: true });
    window.addEventListener('pagehide', function () { clearTimeout(timer); if (port) port.close(); });
