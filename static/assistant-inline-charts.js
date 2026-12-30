/* Isolated inline chart renderer for Trellum chat messages (lazy-loads vendored Chart.js). */
(function () {
    'use strict';

    var CHART_JS_SRC = '/_vendor/chart.umd.min.js';
    var _chartJsPromise = null;
    var _mountedByRoot = new WeakMap();
    var _activeCharts = new Set();
    var _themeObserver = null;
    var _activeModal = null;

    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = String(text);
        return n;
    }

    function ensureChartJs() {
        if (window.Chart) return Promise.resolve(window.Chart);
        if (_chartJsPromise) return _chartJsPromise;
        _chartJsPromise = new Promise(function (resolve, reject) {
            var existing = document.querySelector('script[data-trellum-chat-chartjs="1"]');
            if (existing) {
                existing.addEventListener('load', function () {
                    if (window.Chart) resolve(window.Chart); else reject(new Error('Chart.js unavailable'));
                }, { once: true });
                existing.addEventListener('error', function () {
                    _chartJsPromise = null; reject(new Error('Failed to load Chart.js'));
                }, { once: true });
                return;
            }
            var s = document.createElement('script');
            s.src = CHART_JS_SRC;
            s.async = true;
            s.dataset.trellumChatChartjs = '1';
            s.onload = function () {
                if (window.Chart) resolve(window.Chart);
                else { _chartJsPromise = null; reject(new Error('Chart.js unavailable')); }
            };
            s.onerror = function () {
                _chartJsPromise = null;
                s.remove();
                reject(new Error('Failed to load Chart.js'));
            };
            (document.head || document.documentElement).appendChild(s);
        });
        return _chartJsPromise;
    }

    function parseRgb(raw) {
        if (!raw || typeof raw !== 'string') return null;
        var s = raw.trim();
        var hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(s);
        if (hex) {
            var h = hex[1];
            if (h.length === 3) return [parseInt(h[0] + h[0], 16), parseInt(h[1] + h[1], 16), parseInt(h[2] + h[2], 16)];
            return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
        }
        var m = /^rgba?\(\s*([0-9.]+)[,\s]+([0-9.]+)[,\s]+([0-9.]+)/i.exec(s);
        return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
    }

    function isDarkSurface(panel) {
        var node = panel || document.getElementById('assistantPanel') || document.documentElement;
        var cs = getComputedStyle(node);
        var bg = cs.getPropertyValue('--assistant-card') || cs.getPropertyValue('--bg-card') || cs.getPropertyValue('--bg') || '';
        var rgb = parseRgb(bg);
        if (rgb) {
            var lum = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255;
            return lum < 0.5;
        }
        var attr = (document.documentElement.getAttribute('data-theme') || '').toLowerCase();
        return attr.indexOf('dark') >= 0 || attr === 'midnight' || attr === 'dracula' || attr === 'monokai' || attr === 'nord';
    }

    function readThemeTokens(panel) {
        var node = panel || document.getElementById('assistantPanel') || document.documentElement;
        var cs = getComputedStyle(node);
        var dark = isDarkSurface(node);
        return {
            dark: dark,
            card: (cs.getPropertyValue('--assistant-card') || '').trim() || (dark ? '#181b1f' : '#ffffff'),
            text: (cs.getPropertyValue('--assistant-text') || '').trim() || (dark ? '#f3f4f6' : '#172126'),
            muted: (cs.getPropertyValue('--assistant-text-muted') || '').trim() || (dark ? '#8f96a3' : '#64748b'),
            grid: dark ? 'rgba(255, 255, 255, 0.09)' : 'rgba(15, 23, 42, 0.09)',
            fontFamily: cs.fontFamily || 'sans-serif'
        };
    }

    function paletteFor(chart, tokens) {
        var list = tokens.dark ? chart.paletteDark : chart.paletteLight;
        if (Array.isArray(list) && list.length) return list;
        return ['#0d9488', '#6c7fd8', '#c9861b', '#5fa362', '#b07aa1', '#4c8bf5', '#a98467', '#6fbab5'];
    }

    function formatValue(val, fmt, currency, compact) {
        if (val === null || val === undefined || !isFinite(val)) return '—';
        var num = Number(val);
        if (fmt === 'percent') {
            var pct = num * 100;
            return (Math.abs(pct - Math.round(pct)) < 0.05 ? Math.round(pct) : pct.toFixed(1)) + '%';
        }
        var abs = Math.abs(num);
        var str;
        if (compact && abs >= 1000000) str = (num / 1000000).toFixed(abs >= 10000000 ? 0 : 1).replace(/\.0$/, '') + 'M';
        else if (compact && abs >= 10000) str = (num / 1000).toFixed(1).replace(/\.0$/, '') + 'k';
        else if (Math.abs(num - Math.round(num)) < 1e-9) str = Math.round(num).toLocaleString();
        else str = num.toLocaleString(undefined, { maximumFractionDigits: 2 });
        if (fmt === 'currency' && currency) return currency + ' ' + str;
        return str;
    }

    function downloadCsv(chart) {
        function csvCell(v) {
            var s = v === null || v === undefined ? '' : String(v);
            if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
            return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
        }
        var labels = chart.labels || [];
        var rows = [];
        if (chart.chartType === 'doughnut') {
            rows.push(['Category', 'Value'].map(csvCell).join(','));
            for (var i = 0; i < labels.length; i++) {
                rows.push([labels[i], (chart.data || [])[i]].map(csvCell).join(','));
            }
        } else {
            var dsList = chart.datasets || [];
            rows.push(['Category'].concat(dsList.map(function (d) { return d.label || 'Value'; })).map(csvCell).join(','));
            for (var r = 0; r < labels.length; r++) {
                var line = [labels[r]];
                for (var c = 0; c < dsList.length; c++) line.push((dsList[c].data || [])[r]);
                rows.push(line.map(csvCell).join(','));
            }
        }
        var blob = new Blob([rows.join('\n')], { type: 'text/csv;charset=utf-8' });
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        var slug = String(chart.title || 'chart').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'chart';
        a.href = url;
        a.download = slug + '.csv';
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    }

    function buildTable(chart) {
        var wrap = el('div', 'assistant-md-table');
        var table = document.createElement('table');
        var thead = document.createElement('thead');
        var hr = document.createElement('tr');
        var tbody = document.createElement('tbody');
        var labels = chart.labels || [];
        var fmt = chart.valueFormat || 'number';
        var cur = chart.currency || null;
        if (chart.chartType === 'doughnut') {
            hr.append(el('th', '', 'Category'), el('th', 'num', 'Value'));
            thead.appendChild(hr);
            labels.forEach(function (lbl, i) {
                var tr = document.createElement('tr');
                tr.append(el('td', '', lbl), el('td', 'num', formatValue((chart.data || [])[i], fmt, cur, false)));
                tbody.appendChild(tr);
            });
        } else {
            var dsList = chart.datasets || [];
            hr.appendChild(el('th', '', 'Category'));
            dsList.forEach(function (ds) { hr.appendChild(el('th', 'num', ds.label || 'Value')); });
            thead.appendChild(hr);
            labels.forEach(function (lbl, i) {
                var tr = document.createElement('tr');
                tr.appendChild(el('td', '', lbl));
                dsList.forEach(function (ds) {
                    tr.appendChild(el('td', 'num', formatValue((ds.data || [])[i], fmt, cur, false)));
                });
                tbody.appendChild(tr);
            });
        }
        table.append(thead, tbody);
        wrap.appendChild(table);
        return wrap;
    }

    function computeColumnTotals(datasets, count, hiddenFlags) {
        var totals = new Array(count).fill(0);
        for (var i = 0; i < count; i++) {
            var sum = 0;
            for (var d = 0; d < datasets.length; d++) {
                if (hiddenFlags && hiddenFlags[d]) continue;
                var v = (datasets[d].data || [])[i];
                if (typeof v === 'number' && isFinite(v)) sum += Math.abs(v);
            }
            totals[i] = sum;
        }
        return totals;
    }

    function buildChartJsConfig(chart, tokens, state, onClickPoint) {
        var palette = paletteFor(chart, tokens);
        var fmt = chart.valueFormat || 'number';
        var cur = chart.currency || null;
        var labels = chart.labels || [];
        var normalized = !!(chart.kind === 'stacked_bar' && chart.normalizeToggle && state.normalized);

        if (chart.chartType === 'doughnut') {
            var rawData = (chart.data || []).map(function (v) { return typeof v === 'number' && isFinite(v) ? v : 0; });
            var bg = labels.map(function (_, i) { return palette[i % palette.length]; });
            return {
                type: 'doughnut',
                data: {
                    labels: labels,
                    datasets: [{
                        data: rawData,
                        backgroundColor: bg,
                        borderColor: tokens.card,
                        borderWidth: 2,
                        hoverOffset: 4
                    }]
                },
                options: {
                    animation: false,
                    responsive: true,
                    maintainAspectRatio: false,
                    cutout: '62%',
                    onClick: function (evt, elements, inst) {
                        var hit = elements && elements[0];
                        if (!hit) {
                            var fallback = inst.getElementsAtEventForMode(evt, 'nearest', { intersect: true }, false);
                            hit = fallback && fallback[0];
                        }
                        if (hit && onClickPoint) onClickPoint(hit.index, 0);
                    },
                    onHover: function (evt, elements) {
                        if (evt && evt.native && evt.native.target) {
                            evt.native.target.style.cursor = elements && elements.length ? 'pointer' : '';
                        }
                    },
                    plugins: {
                        legend: { display: false },
                        tooltip: {
                            callbacks: {
                                label: function (ctx) {
                                    var total = 0;
                                    for (var i = 0; i < ctx.dataset.data.length; i++) {
                                        if (ctx.chart.getDataVisibility(i)) total += Number(ctx.dataset.data[i] || 0);
                                    }
                                    var v = Number(ctx.parsed || 0);
                                    var pct = total > 0 ? ((v / total) * 100).toFixed(1) + '%' : '0%';
                                    return ctx.label + ': ' + formatValue(v, fmt, cur, false) + ' (' + pct + ')';
                                }
                            }
                        }
                    }
                }
            };
        }

        var isLine = chart.chartType === 'line';
        var isArea = chart.kind === 'area';
        var dsList = chart.datasets || [];
        var colTotals = normalized ? computeColumnTotals(dsList, labels.length, state.hidden) : null;
        var hasNegative = false;
        var datasets = dsList.map(function (ds, di) {
            var color = palette[(ds.paletteIndex != null ? ds.paletteIndex : di) % palette.length];
            var raw = ds.data || [];
            var plotted = raw.map(function (v, pi) {
                if (typeof v === 'number' && isFinite(v) && v < 0) hasNegative = true;
                if (!normalized) return v;
                if (typeof v !== 'number' || !isFinite(v)) return null;
                var denom = colTotals[pi];
                return denom > 0 ? (v / denom) * 100 : 0;
            });
            var item = {
                label: ds.label || ('Series ' + (di + 1)),
                data: plotted,
                _rawData: raw,
                borderColor: color,
                backgroundColor: isLine
                    ? (isArea ? color + (chart.stacked ? 'a6' : '24') : color + '22')
                    : color + 'cc',
                borderWidth: isLine ? (isArea && chart.stacked ? 1.5 : 2.5) : 1,
                hidden: !!(state.hidden && state.hidden[di])
            };
            if (isLine) {
                item.tension = Number(ds.tension || 0);
                item.spanGaps = false;
                item.pointRadius = isArea ? 0 : (labels.length > 25 ? 1.5 : 3);
                item.pointHoverRadius = 5;
                item.pointHitRadius = 12;
                if (isArea && ds.fill) item.fill = ds.fill;
            } else {
                item.borderRadius = chart.stacked ? 0 : 4;
                item.maxBarThickness = 44;
            }
            return item;
        });

        var valAxis = {
            stacked: !!chart.stacked,
            beginAtZero: !hasNegative,
            max: (normalized && !hasNegative) ? 100 : undefined,
            grid: { color: tokens.grid, drawBorder: false },
            ticks: {
                color: tokens.muted,
                font: { family: tokens.fontFamily, size: 11 },
                callback: function (v) {
                    return normalized ? Math.round(v) + '%' : formatValue(v, fmt, cur, true);
                }
            }
        };
        var catAxis = {
            stacked: !!chart.stacked,
            grid: { display: false, drawBorder: false },
            ticks: {
                color: tokens.muted,
                font: { family: tokens.fontFamily, size: 11 },
                autoSkip: !chart.horizontal,
                maxRotation: 0
            }
        };

        return {
            type: isLine ? 'line' : 'bar',
            data: { labels: labels, datasets: datasets },
            options: {
                animation: false,
                responsive: true,
                maintainAspectRatio: false,
                indexAxis: chart.horizontal ? 'y' : 'x',
                interaction: { mode: 'nearest', intersect: true },
                onClick: function (evt, elements, inst) {
                    var hit = elements && elements[0];
                    if (!hit && !isLine) {
                        var nearest = inst.getElementsAtEventForMode(evt, 'nearest', { intersect: false }, false);
                        hit = nearest && nearest[0];
                    }
                    if (hit && onClickPoint) onClickPoint(hit.index, hit.datasetIndex);
                },
                onHover: function (evt, elements) {
                    if (evt && evt.native && evt.native.target) {
                        evt.native.target.style.cursor = elements && elements.length ? 'pointer' : '';
                    }
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        mode: chart.stacked ? 'index' : 'nearest',
                        intersect: !chart.stacked,
                        callbacks: {
                            label: function (ctx) {
                                var rawArr = ctx.dataset._rawData || ctx.dataset.data;
                                var rawVal = rawArr[ctx.dataIndex];
                                var formatted = formatValue(rawVal, fmt, cur, false);
                                if (chart.kind === 'stacked_bar') {
                                    var total = 0;
                                    ctx.chart.data.datasets.forEach(function (d, di) {
                                        if (!ctx.chart.isDatasetVisible(di)) return;
                                        var v = (d._rawData || d.data)[ctx.dataIndex];
                                        if (typeof v === 'number' && isFinite(v)) total += Math.abs(v);
                                    });
                                    var pct = total > 0 && typeof rawVal === 'number' && isFinite(rawVal)
                                        ? ' (' + ((rawVal / total) * 100).toFixed(1) + '%)'
                                        : '';
                                    return ctx.dataset.label + ': ' + formatted + pct;
                                }
                                return ctx.dataset.label + ': ' + formatted;
                            },
                            footer: function (items) {
                                if (chart.kind !== 'stacked_bar' || !items || !items.length) return '';
                                var idx = items[0].dataIndex;
                                var sum = 0;
                                items[0].chart.data.datasets.forEach(function (d, di) {
                                    if (!items[0].chart.isDatasetVisible(di)) return;
                                    var v = (d._rawData || d.data)[idx];
                                    if (typeof v === 'number' && isFinite(v)) sum += v;
                                });
                                return 'Total: ' + formatValue(sum, fmt, cur, false);
                            }
                        }
                    }
                },
                scales: chart.horizontal ? { x: valAxis, y: catAxis } : { x: catAxis, y: valAxis }
            }
        };
    }

    function updateDoughnutCenter(centerEl, chart, inst) {
        if (!centerEl || chart.chartType !== 'doughnut' || !chart.centerTotal) return;
        var sum = 0;
        var arr = chart.data || [];
        for (var i = 0; i < arr.length; i++) {
            if (inst && typeof inst.getDataVisibility === 'function' && !inst.getDataVisibility(i)) continue;
            if (typeof arr[i] === 'number' && isFinite(arr[i])) sum += arr[i];
        }
        centerEl.replaceChildren(
            el('span', 'assistant-inline-chart-center-lbl', chart.centerLabel || 'Total'),
            el('strong', 'assistant-inline-chart-center-val', formatValue(sum, chart.valueFormat || 'number', chart.currency || null, true))
        );
        centerEl.hidden = false;
    }

    function renderLegend(legendEl, chart, tokens, state, getInst, onUpdate) {
        legendEl.replaceChildren();
        var palette = paletteFor(chart, tokens);
        var items = chart.chartType === 'doughnut'
            ? (chart.labels || []).map(function (lbl, i) { return { label: lbl, color: palette[i % palette.length], index: i }; })
            : (chart.datasets || []).map(function (ds, i) { return { label: ds.label, color: palette[(ds.paletteIndex != null ? ds.paletteIndex : i) % palette.length], index: i }; });
        if (items.length <= 1 && chart.chartType !== 'doughnut') {
            legendEl.hidden = true;
            return;
        }
        legendEl.hidden = false;
        items.forEach(function (item) {
            var hidden = !!(state.hidden && state.hidden[item.index]);
            var btn = el('button', 'assistant-inline-chart-leg' + (hidden ? ' is-off' : ''));
            btn.type = 'button';
            btn.setAttribute('aria-pressed', hidden ? 'false' : 'true');
            var dot = el('span', 'assistant-inline-chart-dot');
            dot.style.backgroundColor = item.color;
            btn.append(dot, el('span', '', item.label));
            btn.addEventListener('click', function () {
                var inst = getInst();
                if (!inst) return;
                if (chart.chartType === 'doughnut') {
                    inst.toggleDataVisibility(item.index);
                    state.hidden[item.index] = !inst.getDataVisibility(item.index);
                    btn.classList.toggle('is-off', !!state.hidden[item.index]);
                    btn.setAttribute('aria-pressed', state.hidden[item.index] ? 'false' : 'true');
                    inst.update();
                } else {
                    var vis = inst.isDatasetVisible(item.index);
                    inst.setDatasetVisibility(item.index, !vis);
                    state.hidden[item.index] = vis;
                    btn.classList.toggle('is-off', !!vis);
                    btn.setAttribute('aria-pressed', vis ? 'false' : 'true');
                    if (chart.kind === 'stacked_bar' && state.normalized) onUpdate();
                    else inst.update();
                }
                if (onUpdate) onUpdate(true);
            });
            legendEl.appendChild(btn);
        });
    }

    function closeActiveModal() {
        if (!_activeModal) return;
        var modal = _activeModal;
        _activeModal = null;
        document.removeEventListener('keydown', modal.onKey, true);
        if (modal.record && modal.record.instance) {
            _activeCharts.delete(modal.record);
            modal.record.instance.destroy();
            modal.record.instance = null;
        }
        modal.overlay.remove();
        if (modal.opener && modal.opener.isConnected) modal.opener.focus({ preventScroll: true });
    }

    function appendScaleToggle(targetActions, chart, targetState, onToggle) {
        if (chart.kind !== 'stacked_bar' || !chart.normalizeToggle) return null;
        var seg = el('div', 'assistant-inline-chart-seg');
        seg.setAttribute('role', 'group');
        seg.setAttribute('aria-label', 'Stack scale');
        var absBtn = el('button', 'assistant-inline-chart-seg-btn' + (targetState.normalized ? '' : ' is-active'), 'Absolute');
        absBtn.type = 'button';
        absBtn.setAttribute('aria-pressed', targetState.normalized ? 'false' : 'true');
        var pctBtn = el('button', 'assistant-inline-chart-seg-btn' + (targetState.normalized ? ' is-active' : ''), '%');
        pctBtn.type = 'button';
        pctBtn.setAttribute('aria-pressed', targetState.normalized ? 'true' : 'false');
        absBtn.addEventListener('click', function () {
            if (!targetState.normalized) return;
            targetState.normalized = false;
            absBtn.classList.add('is-active'); absBtn.setAttribute('aria-pressed', 'true');
            pctBtn.classList.remove('is-active'); pctBtn.setAttribute('aria-pressed', 'false');
            if (onToggle) onToggle();
        });
        pctBtn.addEventListener('click', function () {
            if (targetState.normalized) return;
            targetState.normalized = true;
            pctBtn.classList.add('is-active'); pctBtn.setAttribute('aria-pressed', 'true');
            absBtn.classList.remove('is-active'); absBtn.setAttribute('aria-pressed', 'false');
            if (onToggle) onToggle();
        });
        seg.append(absBtn, pctBtn);
        targetActions.appendChild(seg);
        return seg;
    }

    function openExpandModal(chart, opener, state, onClickPoint) {
        closeActiveModal();
        var panel = opener.closest('#assistantPanel');
        var tokens = readThemeTokens(panel);
        var overlay = el('div', 'assistant-inline-chart-modal');
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', chart.title || 'Chart');

        var dialog = el('div', 'assistant-inline-chart-dialog');
        var head = el('div', 'assistant-inline-chart-head');
        var titleWrap = el('div', 'assistant-inline-chart-titlebox');
        titleWrap.appendChild(el('h3', 'assistant-inline-chart-title', chart.title || 'Chart'));
        if (chart.subtitle) titleWrap.appendChild(el('p', 'assistant-inline-chart-sub', chart.subtitle));
        var actions = el('div', 'assistant-inline-chart-actions');
        var modalState = { normalized: !!state.normalized, hidden: Object.assign({}, state.hidden || {}) };
        var inst = null;
        var record = null;
        appendScaleToggle(actions, chart, modalState, function () { if (record && record.rebuild) record.rebuild(); });
        var closeBtn = el('button', 'assistant-inline-chart-btn', 'Close');
        closeBtn.type = 'button';
        closeBtn.addEventListener('click', closeActiveModal);
        actions.appendChild(closeBtn);
        head.append(titleWrap, actions);

        var legendEl = el('div', 'assistant-inline-chart-legend');
        var plot = el('div', 'assistant-inline-chart-plot is-expanded');
        var canvas = document.createElement('canvas');
        plot.appendChild(canvas);
        var centerEl = el('div', 'assistant-inline-chart-center');
        centerEl.hidden = true;
        plot.appendChild(centerEl);
        var hint = el('p', 'assistant-inline-chart-hint', 'Click any bar, point, or slice to ask about it in chat.');

        dialog.append(head, legendEl, plot, hint);
        overlay.appendChild(dialog);
        (panel || document.body).appendChild(overlay);

        record = {
            chart: chart,
            canvas: canvas,
            panel: panel,
            state: modalState,
            legendEl: legendEl,
            centerEl: centerEl,
            instance: null,
            rebuild: null
        };
        function rebuild(centerOnly) {
            if (centerOnly && inst) {
                updateDoughnutCenter(centerEl, chart, inst);
                return;
            }
            var t = readThemeTokens(panel);
            if (inst) inst.destroy();
            inst = new window.Chart(canvas.getContext('2d'), buildChartJsConfig(chart, t, modalState, function (pi, si) {
                closeActiveModal();
                onClickPoint(pi, si);
            }));
            record.instance = inst;
            if (chart.chartType === 'doughnut') {
                Object.keys(modalState.hidden).forEach(function (k) {
                    if (modalState.hidden[k]) inst.toggleDataVisibility(Number(k));
                });
                inst.update();
                updateDoughnutCenter(centerEl, chart, inst);
            }
            renderLegend(legendEl, chart, t, modalState, function () { return inst; }, rebuild);
        }
        record.rebuild = function () { rebuild(false); };
        _activeCharts.add(record);
        if (window.Chart) rebuild(false);

        function onKey(e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeActiveModal(); return; }
            if (e.key !== 'Tab') return;
            var focusables = Array.from(dialog.querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')).filter(function (n) {
                return n.offsetParent !== null || n.getClientRects().length > 0;
            });
            if (!focusables.length) { e.preventDefault(); return; }
            var first = focusables[0], last = focusables[focusables.length - 1];
            if (e.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
                e.preventDefault(); last.focus();
            } else if (!e.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
                e.preventDefault(); first.focus();
            }
        }
        overlay.addEventListener('click', function (e) { if (e.target === overlay) closeActiveModal(); });
        document.addEventListener('keydown', onKey, true);
        _activeModal = { overlay: overlay, record: record, opener: opener, onKey: onKey };
        closeBtn.focus({ preventScroll: true });
    }

    function ensureThemeObserver() {
        if (_themeObserver || typeof MutationObserver === 'undefined') return;
        _themeObserver = new MutationObserver(function () {
            _activeCharts.forEach(function (rec) {
                if (!rec.canvas.isConnected) {
                    if (rec.instance) rec.instance.destroy();
                    _activeCharts.delete(rec);
                    return;
                }
                if (rec.rebuild) rec.rebuild();
            });
            if (!_activeCharts.size && _themeObserver) {
                _themeObserver.disconnect();
                _themeObserver = null;
            }
        });
        _themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'data-theme-mode', 'class', 'style'] });
        if (document.body) _themeObserver.observe(document.body, { attributes: true, attributeFilter: ['data-theme', 'class'] });
    }

    function formatReplyValue(val, fmt, currency) {
        if (val === null || val === undefined || typeof val === 'boolean') return 'missing';
        if (typeof val !== 'number') return String(val);
        if (!isFinite(val)) return 'missing';
        if (fmt === 'percent') {
            var pct = val * 100;
            return (Number.isInteger(pct) ? String(pct) : pct.toFixed(1)) + '%';
        }
        var num = Number.isInteger(val)
            ? Math.trunc(val).toLocaleString('en-US')
            : val.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        if (fmt === 'currency' && currency) return currency + ' ' + num;
        return num;
    }

    function buildReplyExcerpt(chart, pointIndex, seriesIndex) {
        var title = chart.title || 'Chart';
        var fmt = chart.valueFormat || 'number';
        var cur = chart.currency || null;
        if (pointIndex == null) {
            var kindLabel = String(chart.kind || 'chart').replace(/_/g, ' ');
            return 'Chart "' + title + '" (' + kindLabel + ')';
        }
        var label = (chart.labels || [])[pointIndex];
        if (chart.chartType === 'doughnut') {
            var dval = (chart.data || [])[pointIndex];
            return 'Chart "' + title + '" · ' + label + ': ' + formatReplyValue(dval, fmt, cur);
        }
        var dsList = chart.datasets || [];
        var ds = dsList[seriesIndex || 0] || dsList[0] || {};
        var val = (ds.data || [])[pointIndex];
        var formatted = formatReplyValue(val, fmt, cur);
        if (dsList.length > 1 && ds.label) {
            return 'Chart "' + title + '" · ' + ds.label + ' · ' + label + ': ' + formatted;
        }
        return 'Chart "' + title + '" · ' + label + ': ' + formatted;
    }

    function destroyIn(root) {
        if (!root) return;
        if (_activeModal && (!_activeModal.overlay.isConnected || root.contains(_activeModal.overlay) || (_activeModal.opener && root.contains(_activeModal.opener)))) {
            closeActiveModal();
        }
        var list = _mountedByRoot.get(root);
        if (list) {
            list.forEach(function (rec) {
                if (rec.instance) rec.instance.destroy();
                _activeCharts.delete(rec);
            });
            _mountedByRoot.delete(root);
        }
        Array.from(_activeCharts).forEach(function (rec) {
            if (!rec.canvas.isConnected || (root.contains && root.contains(rec.canvas))) {
                if (rec.instance) rec.instance.destroy();
                _activeCharts.delete(rec);
            }
        });
    }

    function mount(msgEl, charts, options) {
        if (!msgEl || !Array.isArray(charts) || !charts.length) return;
        var prev = msgEl.querySelector('.assistant-inline-charts');
        if (prev) { destroyIn(prev); prev.remove(); }

        var opts = options || {};
        var panel = msgEl.closest('#assistantPanel');
        var scroller = msgEl.closest('#assistantMessages');
        var wrap = el('div', 'assistant-inline-charts');
        var bodyEl = msgEl.querySelector('.assistant-message-body');
        if (bodyEl && bodyEl.nextSibling) msgEl.insertBefore(wrap, bodyEl.nextSibling);
        else msgEl.appendChild(wrap);

        var mountedRecords = [];
        _mountedByRoot.set(wrap, mountedRecords);

        var cards = charts.map(function (chart, chartIdx) {
            var state = { normalized: false, hidden: {} };
            var card = el('section', 'assistant-inline-chart');
            card.setAttribute('aria-label', chart.title || 'Inline chart');

            var head = el('div', 'assistant-inline-chart-head');
            var titleBox = el('div', 'assistant-inline-chart-titlebox');
            titleBox.appendChild(el('h3', 'assistant-inline-chart-title', chart.title || 'Chart'));
            if (chart.subtitle) titleBox.appendChild(el('p', 'assistant-inline-chart-sub', chart.subtitle));

            var actions = el('div', 'assistant-inline-chart-actions');
            var rebuildFn = null;
            appendScaleToggle(actions, chart, state, function () { if (rebuildFn) rebuildFn(); });

            function triggerReply(pointIdx, seriesIdx) {
                if (!opts.onReply) return;
                opts.onReply({
                    chartIndex: chartIdx,
                    pointIndex: pointIdx == null ? null : pointIdx,
                    seriesIndex: seriesIdx == null ? null : seriesIdx,
                    excerpt: buildReplyExcerpt(chart, pointIdx, seriesIdx)
                });
            }

            var askBtn = el('button', 'assistant-inline-chart-btn', 'Ask');
            askBtn.type = 'button';
            askBtn.title = 'Ask about this chart';
            askBtn.addEventListener('click', function () { triggerReply(null, null); });

            var expandBtn = el('button', 'assistant-inline-chart-btn', 'Expand');
            expandBtn.type = 'button';
            expandBtn.title = 'Expand chart';
            expandBtn.addEventListener('click', function () {
                openExpandModal(chart, expandBtn, state, triggerReply);
            });

            var csvBtn = el('button', 'assistant-inline-chart-btn', 'CSV');
            csvBtn.type = 'button';
            csvBtn.title = 'Download chart data as CSV';
            csvBtn.addEventListener('click', function () { downloadCsv(chart); });

            actions.append(askBtn, expandBtn, csvBtn);
            head.append(titleBox, actions);

            var legendEl = el('div', 'assistant-inline-chart-legend');
            var plot = el('div', 'assistant-inline-chart-plot' + (chart.chartType === 'doughnut' ? ' is-doughnut' : ''));
            if (chart.horizontal && Array.isArray(chart.labels)) {
                var h = Math.min(340, Math.max(180, chart.labels.length * 30 + 48));
                plot.style.height = h + 'px';
            }
            var canvas = document.createElement('canvas');
            canvas.setAttribute('role', 'img');
            canvas.setAttribute('aria-label', chart.title || 'Chart canvas');
            plot.appendChild(canvas);

            var centerEl = el('div', 'assistant-inline-chart-center');
            centerEl.hidden = true;
            plot.appendChild(centerEl);

            var statusEl = el('p', 'assistant-inline-chart-status', 'Loading chart…');

            var foot = el('div', 'assistant-inline-chart-foot');
            var tableDetails = el('details', 'assistant-inline-chart-table');
            var rowCount = (chart.labels || []).length;
            tableDetails.appendChild(el('summary', '', 'View data (' + rowCount + (rowCount === 1 ? ' row)' : ' rows)')));
            tableDetails.appendChild(buildTable(chart));
            foot.appendChild(tableDetails);

            if (opts.canBuildReport && opts.onBuildReport) {
                var buildBtn = el('button', 'assistant-inline-chart-link', 'Build full report');
                buildBtn.type = 'button';
                buildBtn.addEventListener('click', function () { opts.onBuildReport(chart, buildBtn); });
                foot.appendChild(buildBtn);
            }

            card.append(head, legendEl, plot, statusEl, foot);
            wrap.appendChild(card);

            var rec = {
                chart: chart, canvas: canvas, panel: panel, state: state,
                legendEl: legendEl, centerEl: centerEl, instance: null, rebuild: null,
                statusEl: statusEl, plot: plot, tableDetails: tableDetails,
                triggerReply: triggerReply
            };
            rebuildFn = function () {
                if (!canvas.isConnected || !window.Chart) return;
                var tokens = readThemeTokens(panel);
                if (rec.instance) rec.instance.destroy();
                rec.instance = new window.Chart(canvas.getContext('2d'), buildChartJsConfig(chart, tokens, state, triggerReply));
                if (chart.chartType === 'doughnut') {
                    Object.keys(state.hidden).forEach(function (k) {
                        if (state.hidden[k]) rec.instance.toggleDataVisibility(Number(k));
                    });
                    rec.instance.update();
                    updateDoughnutCenter(centerEl, chart, rec.instance);
                }
                renderLegend(legendEl, chart, tokens, state, function () { return rec.instance; }, function (centerOnly) {
                    if (centerOnly) updateDoughnutCenter(centerEl, chart, rec.instance);
                    else if (rec.rebuild) rec.rebuild();
                });
            };
            rec.rebuild = rebuildFn;
            mountedRecords.push(rec);
            _activeCharts.add(rec);
            return rec;
        });

        ensureThemeObserver();
        ensureChartJs().then(function () {
            if (!wrap.isConnected) { destroyIn(wrap); return; }
            cards.forEach(function (rec) {
                rec.statusEl.hidden = true;
                rec.plot.hidden = false;
                rec.rebuild();
            });
            if (scroller && opts.onRendered) opts.onRendered();
        }).catch(function () {
            if (!wrap.isConnected) return;
            cards.forEach(function (rec) {
                rec.plot.hidden = true;
                rec.legendEl.hidden = true;
                rec.statusEl.hidden = false;
                rec.statusEl.textContent = 'Chart preview unavailable offline. Showing verified data below.';
                rec.tableDetails.open = true;
            });
        });
    }

    window.TrellumAssistantCharts = {
        mount: mount,
        destroyIn: destroyIn,
        ensureChartJs: ensureChartJs
    };
})();
