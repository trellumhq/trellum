/* ── AI assistant widget ───────────────────────────────────────────────────
 * Self-initializing: injects an "Ask" button into the page header (report
 * pages: .fw-header-right, in front of the Options menu; dashboard: the
 * .shell-tools or .tl-console-header cluster beside Search) plus a chat panel. It uses
 * a non-resizing overlay on larger screens and becomes a bottom sheet on
 * phones, where a full-width pill replaces the header button. Saved history
 * and an editable draft remain reachable when AI is unavailable.
 *
 * Auth is the portal session cookie — every request goes out with
 * credentials:'same-origin' plus the CSRF token when it mutates state.
 * The widget is studio-scoped: it derives its API base from the page it is
 * running on (/s/<org>/<studio>/…) and stays hidden anywhere else.
 */
(function () {
    'use strict';

    // Guard against double-injection (portal inlines the widget; report
    // pages load it via /api/assistant/widget.js).
    if (window.__assistantWidgetLoaded) return;
    window.__assistantWidgetLoaded = true;

    // ── Studio context ────────────────────────────────────────────────
    // Everything the assistant can read is scoped to one studio, so the
    // widget only exists on studio pages: the dashboard, its settings and
    // every built report page under /s/<org>/<studio>/r/<slug>/.
    var _ctx = /^\/s\/([a-z0-9-]+)\/([a-z0-9-]+)(?:\/|$)/.exec(window.location.pathname);
    var API_BASE = _ctx ? ('/s/' + _ctx[1] + '/' + _ctx[2] + '/api/assistant') : null;
    var IS_REPORT = /^\/s\/[a-z0-9-]+\/[a-z0-9-]+\/r\//.test(window.location.pathname);
    var HOSTED_BY_CONSOLE = false;
    try {
        HOSTED_BY_CONSOLE = window.parent !== window
            && !!window.parent.TrellumConsoleReportHost
            && !!window.parent.TrellumConsoleReportHost.contextFor(window);
    } catch (e) {}

    // Only the owning studio document installs the widget and its lifecycle
    // handlers. Hosted report frames have no panel to clean up on departure.
    if (!API_BASE || HOSTED_BY_CONSOLE) return;

    function getCookie(name) {
        var match = ('; ' + document.cookie).split('; ' + name + '=');
        if (match.length !== 2) return null;
        return decodeURIComponent(match.pop().split(';').shift());
    }

    function _fetch(url, options) {
        options = options || {};
        options.credentials = 'same-origin';
        options.headers = options.headers || {};
        options.headers['X-Trellum-Chat-Purpose'] = purpose();
        var actor = workspace || document.querySelector('[data-console-actor]');
        if (actor) options.headers['X-Trellum-Chat-Actor'] = availabilityActor || (workspace ? workspace.dataset.assistantUser : actor.dataset.consoleActor);
        if (!actor && availabilityActor) options.headers['X-Trellum-Chat-Actor'] = availabilityActor;
        var method = (options.method || 'GET').toUpperCase();
        if (method !== 'GET' && method !== 'HEAD') {
            var token = getCookie('csrftoken');
            if (token) options.headers['X-CSRFToken'] = token;
        }
        return fetch(url, options);
    }

    var workspace = document.querySelector('[data-assistant-workspace]');
    var canAuthorWorkspace = !!(workspace && workspace.dataset.regenerationAuthor === '1');
    var canDraftReport = false;
    function repositoryBlocked() {
        var state = workspace && workspace.dataset.repositoryState;
        return state === 'missing' || state === 'incomplete';
    }
    function allowRepositoryAction(action, trigger) {
        if (!repositoryBlocked()) return canAuthorWorkspace;
        var dialog = byId('chatRepositoryDialog');
        var settings = byId('chatRepositorySettings');
        var incomplete = workspace.dataset.repositoryState === 'incomplete';
        var title = incomplete ? 'Finish repository setup' : 'Connect a repository';
        var outcome = {
            build: 'build a report', draft: 'draft a report', keep: 'keep this version',
            publishReport: 'publish this report', publishAnalysis: 'publish this analysis'
        }[action];
        byId('chatRepositoryHeading').textContent = title + (outcome ? ' to ' + outcome : '');
        var detail = 'Trellum saves report and analysis files in your repository.';
        if (action === 'keep' || action === 'draft' || action === 'build') {
            detail = 'Setup is required to save drafts. They stay private in Chat until you publish.';
        }
        if (!settings.hasAttribute('href')) {
            detail = 'Ask a studio administrator to ' + (incomplete ? 'finish setting up the repository.' : 'connect a repository.');
        }
        byId('chatRepositoryDetail').textContent = detail;
        if (!dialog.open) {
            dialog.addEventListener('close', function () {
                var fallback = byId('chatRepositoryAction');
                if (trigger && trigger.getClientRects().length) trigger.focus({ preventScroll: true });
                else if (fallback.getClientRects().length) fallback.focus({ preventScroll: true });
                else input().focus({ preventScroll: true });
            }, { once: true });
            dialog.showModal();
        }
        return false;
    }
    function updateRepositoryState(state, settingsUrl) {
        var previous = workspace.dataset.repositoryState;
        var settings = byId('chatRepositorySettings');
        var setup = byId('chatRepositoryAction');
        canAuthorWorkspace = state === 'ready';
        workspace.dataset.regenerationAuthor = canAuthorWorkspace ? '1' : '0';
        workspace.dataset.repositoryState = state;
        var setupFocused = document.activeElement === setup;
        setup.hidden = !repositoryBlocked();
        if (setup.hidden && setupFocused) input().focus({ preventScroll: true });
        settings.textContent = state === 'incomplete' ? 'Finish repository setup' : 'Connect repository';
        setup.textContent = settingsUrl ? settings.textContent : 'Repository required';
        if (settingsUrl) settings.href = settingsUrl + '?from=chat';
        else settings.removeAttribute('href');
        settings.hidden = !settingsUrl;
        byId('chatRepositoryCancel').textContent = settingsUrl ? 'Maybe later' : 'Close';
        if (previous !== state) {
            if (state !== 'ready') workspace.dispatchEvent(new CustomEvent('trellum:workspace-read-only'));
            var dialog = byId('chatRepositoryDialog');
            if (dialog.open) dialog.close();
            var hint = messages().querySelector('.assistant-empty');
            if (hint) { hint.remove(); appendEmptyHint(); }
            workspace.dispatchEvent(new CustomEvent('trellum:workspace-repository-changed'));
        }
    }
    var S = window.TrellumAssistantShared;
    function purpose() { return workspace ? 'workspace' : _contextReport ? 'report_qa' : 'portal'; }
    var workspaceUI = null, sessionLoading = false, decisionPending = false;
    var _sessionAbort = null, _decisionAbort = null;
    var sessionId = null;
    var busy = false;
    var available = false;
    var availabilityActor = null;
    var _deadline = null;  // seconds a reply may take, from the probe
    var _chart = null;     // section the next question is about (report pages)
    var _hostedDocument = null;
    var _directReport = /\/r\/([A-Za-z0-9_-]+)\//.exec(window.location.pathname);
    var _contextReport = _directReport ? _directReport[1] : null;
    var sessionScope = null, sessionReport = null;

    // The conversation follows the user across portal + report pages:
    // session id and open/closed state persist in localStorage, and the
    // transcript is re-rendered from the server on every page load.
    var LS_SESSION = 'assistant_session_id';
    var LS_OPEN = 'assistant_open';
    var LS_WIDTH = 'assistant_width';
    var LS_PINS = 'assistant_pins';

    function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
    function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
    function lsJson(k) { try { return JSON.parse(lsGet(k)) || {}; } catch (e) { return {}; } }

    // Purpose and report identities never share a transcript pointer.
    var STUDIO_KEY = _ctx ? _ctx[1] + '/' + _ctx[2] : '';
    function sessionMap() { return lsJson(LS_SESSION + '_v2'); }
    function reportKey(slug) { return STUDIO_KEY + '/report_qa/' + slug; }
    function purposeKey() { return _contextReport ? reportKey(_contextReport) : STUDIO_KEY + '/' + purpose(); }
    function storedSession() { return sessionMap()[purposeKey()] || null; }
    function storeSession(id) {
        if (workspace) return;
        var m = sessionMap(), key = purposeKey();
        if (id) m[key] = id; else delete m[key];
        lsSet(LS_SESSION + '_v2', JSON.stringify(m));
    }

    // A deep link from an alert email (?assistant=<session id>, minted by
    // the from-alert entry): adopt that conversation for this studio and open
    // the panel. Read at load, before url_sync rewrites the query string, and
    // stripped so a refresh does not repeat it -- the ?rdw=1 shape.
    var _deep = _ctx && /(?:^|[?&])assistant=(\d+)(?:&|$)/.exec(window.location.search);
    var _openRequested = _ctx && /(?:^|[?&])assistant=open(?:&|$)/.test(window.location.search);
    if (_deep && !workspace) {
        storeSession(parseInt(_deep[1], 10));
        lsSet(LS_OPEN, '1');
        try {
            var _sp = new URLSearchParams(window.location.search);
            _sp.delete('assistant');
            var _qs = _sp.toString();
            history.replaceState(history.state, '', window.location.pathname + (_qs ? '?' + _qs : '') + window.location.hash);
        } catch (e) {}
    }
    if (_openRequested && !workspace) {
        lsSet(LS_OPEN, '1');
        try {
            var _openSp = new URLSearchParams(window.location.search);
            _openSp.delete('assistant');
            var _openQs = _openSp.toString();
            history.replaceState(history.state, '', window.location.pathname + (_openQs ? '?' + _openQs : '') + window.location.hash);
        } catch (e) {}
    }

    // Layout breakpoints (px), mirrored by the media queries in assistant.css:
    // bottom sheet at <= BP_SHEET, docked panel at >= BP_DOCK, floating
    // overlay in between.
    var BP_SHEET = 640;
    var BP_DOCK = 1024;
    var W_MIN = 360, W_MAX = 560, W_DEFAULT = 420;

    // ── DOM scaffolding ────────────────────────────────────────────────

    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text) e.textContent = text;
        return e;
    }

    // The one glyph the widget uses: a four-point spark in currentColor.
    var SPARK = '<svg class="assistant-spark" viewBox="0 0 16 16" width="16" height="16" ' +
        'fill="currentColor" aria-hidden="true"><path d="M8 0c.5 4.2 2.3 6.9 8 8-5.7 1.1-7.5 3.8-8 8' +
        '-.5-4.2-2.3-6.9-8-8 5.7-1.1 7.5-3.8 8-8z"/></svg>';

    var ask = el('button', 'assistant-ask assistant-hidden');
    ask.id = 'assistantAsk';
    ask.type = 'button';
    ask.title = 'Ask the AI assistant (Ctrl+/)';
    ask.setAttribute('aria-label', 'Ask the AI assistant');
    ask.setAttribute('aria-expanded', 'false');
    ask.setAttribute('aria-controls', 'assistantPanel');
    ask.innerHTML = SPARK + '<span>AI assistant</span>';

    // Phone-only launcher: a full-width pill above the safe area.
    var pill = el('button', 'assistant-pill assistant-hidden');
    pill.id = 'assistantPill';
    pill.type = 'button';
    pill.setAttribute('aria-expanded', 'false');
    pill.setAttribute('aria-controls', 'assistantPanel');
    pill.innerHTML = SPARK + '<span>' + (IS_REPORT ? 'Ask about this report' : 'Ask about this studio') + '</span>';

    var panel = el('div');
    panel.id = 'assistantPanel';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'AI assistant');
    panel.innerHTML =
        '<div class="assistant-resize" id="assistantResize" title="Drag to resize"></div>' +
        '<div class="assistant-grab"></div>' +
        '<div class="assistant-header" id="assistantHeader">' +
        '  ' + SPARK +
        '  <div><div class="assistant-title">AI assistant</div>' +
        '  <div class="assistant-sub">Ask about reports, charts &amp; data</div></div>' +
        '  <span style="flex:1"></span>' +
        '  <button id="assistantTall" class="assistant-sheet-only" title="Expand" aria-label="Expand" aria-pressed="false">⤢</button>' +
        '  <button id="assistantHistory" aria-controls="assistantHistoryPop" title="Conversation history" aria-label="Conversation history" aria-haspopup="true" aria-expanded="false">History</button>' +
        '  <button id="assistantNew" title="Start a new conversation" aria-label="Start a new conversation">+</button>' +
        '  <button id="assistantClose" title="Close" aria-label="Close the assistant">✕</button>' +
        '</div>' +
        '<div class="assistant-history" id="assistantHistoryPop" role="menu" aria-label="Conversations" hidden></div>' +
        '<details class="assistant-pinned" id="assistantPinned" hidden open>' +
        '  <summary>Pinned</summary><div class="assistant-pinned-body"></div>' +
        '</details>' +
        '<div class="assistant-about" id="assistantAbout" hidden></div>' +
        '<div class="assistant-messages" id="assistantMessages" aria-live="polite"></div>' +
        '<div class="assistant-activity" id="assistantActivity" role="status" hidden></div>' +
        '<div id="assistantSystemStatus" class="assistant-activity" role="status" hidden></div>' +
        '<div id="assistantAvailability" class="assistant-activity" role="status" hidden></div>' +
        '<section class="assistant-clarify" id="assistantClarify" aria-label="Clarification needed" hidden></section>' +
        '<div class="assistant-input-row">' +
        '  <div class="assistant-reply-bar" id="assistantReplyBar" hidden>' +
        '    <span class="assistant-reply-bar-icon" aria-hidden="true"><svg class="assistant-act-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 4 2.5 8l4 4"/><path d="M3 8h6.5a4 4 0 0 1 4 4v.5"/></svg></span>' +
        '    <button type="button" class="assistant-reply-bar-body" id="assistantReplyJump" title="Scroll to original response"><div class="assistant-reply-bar-title">Replying to assistant</div><div class="assistant-reply-bar-excerpt" id="assistantReplyExcerpt"></div></button>' +
        '    <button type="button" class="assistant-reply-close" id="assistantReplyClear" aria-label="Remove reply reference" title="Remove reply reference">×</button>' +
        '  </div>' +
        '  <div class="assistant-capture-chips" id="assistantCaptureChips" aria-label="Attached analysis evidence" hidden></div>' +
        '  <div class="assistant-context-chips" id="assistantContextChips" aria-label="Context for your next message"></div>' +
        '  <textarea id="assistantInput" rows="1" aria-label="Your question" placeholder="Type your message…"></textarea>' +
        '  <div class="assistant-composer-actions"><div class="assistant-composer-left"><button type="button" id="assistantAddContext" aria-expanded="false" aria-controls="assistantContextPicker" title="Add context"><svg class="assistant-context-plus" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M8 3.5v9M3.5 8h9"/></svg><span>Add context</span><span class="assistant-context-count" aria-hidden="true" hidden></span></button>' +
        (workspace && workspace.dataset.repositoryState
            ? '<button type="button" id="assistantAttachEvidence" class="assistant-attach-btn" title="Attach .trellum-capture.json evidence"><svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="12" height="10" rx="1.5"/><circle cx="5.5" cy="6.5" r="1"/><path d="M3 11.5 6.5 8l2.5 2.5L11 8.5l2 3"/></svg><span>Attach evidence</span></button><input type="file" id="assistantCaptureFile" accept=".json,application/json" hidden>'
            : '') +
        '</div><button id="assistantSend" aria-label="Send">Send</button></div>' +
        '</div>';

    var contextRefs = [], contextAbort = null, contextSerial = 0, contextTimer = null;
    function wireRef(r) { var ref = { kind: r.kind, id: r.id }; if (r.revision) ref.revision = r.revision; return ref; }
    function validRef(r) { return r && ['report', 'source', 'work'].indexOf(r.kind) >= 0 && typeof r.id === 'string' && r.id.length <= 2048 && (!r.revision || typeof r.revision === 'string' && r.revision.length <= 256); }
    var CTX_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
    var CTX_ICONS = {
        report: CTX_SVG + '<rect x="2.5" y="2" width="11" height="12" rx="2"/><path d="M5.5 10.5V8M8 10.5V5.5M10.5 10.5V7"/></svg>',
        source: CTX_SVG + '<ellipse cx="8" cy="4" rx="5" ry="1.8"/><path d="M3 4v8c0 1 2.2 1.8 5 1.8s5-.8 5-1.8V4"/><path d="M3 8c0 1 2.2 1.8 5 1.8s5-.8 5-1.8"/></svg>',
        work: CTX_SVG + '<path d="M8 2.5 9.3 6.7 13.5 8 9.3 9.3 8 13.5 6.7 9.3 2.5 8 6.7 6.7Z"/></svg>'
    };
    var CTX_CHECK = CTX_SVG.replace('stroke-width="1.5"', 'stroke-width="1.8"') + '<path d="M3.5 8.5 6.5 11.5 12.5 4.5"/></svg>';
    var CTX_X = CTX_SVG.replace('stroke-width="1.5"', 'stroke-width="1.7"') + '<path d="M4.5 4.5 11.5 11.5M11.5 4.5 4.5 11.5"/></svg>';
    function contextIcon(kind, cls) { var icon = el('span', cls); icon.setAttribute('aria-hidden', 'true'); icon.innerHTML = CTX_ICONS[kind] || CTX_ICONS.report; return icon; }
    function paintContext() {
        var chips = byId('assistantContextChips'); chips.replaceChildren();
        contextRefs.forEach(function (ref, i) {
            var name = ref.label || ref.id;
            var chip = el('button', 'assistant-context-chip'); chip.type = 'button'; chip.dataset.kind = ref.kind; chip.title = name; chip.disabled = sessionLoading;
            chip.setAttribute('aria-label', 'Remove context: ' + name);
            var remove = el('span', 'assistant-context-chip-x'); remove.setAttribute('aria-hidden', 'true'); remove.innerHTML = CTX_X;
            chip.append(contextIcon(ref.kind, 'assistant-context-chip-icon'), el('span', 'assistant-context-chip-label', name.slice(0, 200)), remove);
            chip.addEventListener('click', function () { if (ref.chart) _chart = null; contextRefs.splice(i, 1); paintContext(); input().dispatchEvent(new Event('input')); input().focus({ preventScroll: true }); });
            chips.appendChild(chip);
        });
        var count = document.querySelector('#assistantAddContext .assistant-context-count');
        if (count) { count.textContent = String(contextRefs.length); count.hidden = !contextRefs.length; }
    }
    function syncContextKinds() {
        var kinds = byId('assistantContextKind'); if (!kinds) return;
        Array.from(kinds.options).forEach(function (o) {
            var tab = document.querySelector('.assistant-context-tab[data-kind="' + o.value + '"]'); if (!tab) return;
            tab.hidden = o.hidden; tab.setAttribute('aria-pressed', String(o.value === kinds.value));
        });
    }
    function addContext(ref) {
        if (!validRef(ref)) return false;
        var existing = contextRefs.find(function (r) {
            return r.kind === ref.kind && r.id === ref.id && (!r.queuedOrigin || r.revision === ref.revision);
        });
        if (existing) { existing.revision = ref.revision; existing.label = ref.label; existing.chart = ref.chart || null; if (!ref.chart) _chart = null; } else {
            if (contextRefs.length >= 8) {
                var msg = 'Up to eight references per message. Remove one to add another.';
                if (byId('assistantContextStatus')) byId('assistantContextStatus').textContent = msg;
                var picker = byId('assistantContextPicker');
                if (!picker || picker.hidden) appendErrorBanner(msg);
                return false;
            }
            contextRefs.push(ref);
        }
        paintContext(); input().dispatchEvent(new Event('input')); return true;
    }
    var openContextPicker, contextTrigger;
    function closeContextPicker() {
        var trigger = contextTrigger;
        invalidateContext();
        if (trigger && trigger.isConnected) trigger.focus({ preventScroll: true });
    }
    function invalidateContext() {
        ++contextSerial; clearTimeout(contextTimer); if (contextAbort) contextAbort.abort(); contextAbort = null;
        var picker = byId('assistantContextPicker');
        if (picker) {
            picker.hidden = true;
            picker.querySelector('.assistant-context-choices').replaceChildren();
        }
        if (contextTrigger) contextTrigger.setAttribute('aria-expanded', 'false');
        contextTrigger = null;
    }
    function mountContextPicker() {
        var picker = el('div', 'assistant-context-picker'); picker.id = 'assistantContextPicker'; picker.hidden = true;
        picker.setAttribute('role', 'dialog'); picker.setAttribute('aria-label', 'Add context from this studio');
        var head = el('div', 'assistant-context-head');
        var title = el('div', 'assistant-context-title'), titleText = el('span', '', 'Add context');
        title.append(titleText, el('span', 'assistant-context-scope', _ctx ? _ctx[2] : 'This studio'));
        var close = el('button', 'assistant-context-close'); close.type = 'button'; close.setAttribute('aria-label', 'Close context picker'); close.title = 'Close'; close.innerHTML = CTX_X;
        close.addEventListener('click', closeContextPicker);
        head.append(title, close);
        var kinds = el('select'); kinds.id = 'assistantContextKind'; kinds.setAttribute('aria-label', 'Context type'); kinds.hidden = true;
        var tabs = el('div', 'assistant-context-tabs'); tabs.setAttribute('role', 'group'); tabs.setAttribute('aria-label', 'Context type');
        [['report', 'Reports'], ['source', 'Data sources'], ['work', 'This chat']].forEach(function (v) {
            var o = el('option', '', v[1]); o.value = v[0]; kinds.appendChild(o);
            var tab = el('button', 'assistant-context-tab', v[1]); tab.type = 'button'; tab.dataset.kind = v[0]; tab.setAttribute('aria-pressed', 'false');
            tab.addEventListener('click', function () { if (kinds.value === v[0]) return; kinds.value = v[0]; kinds.dispatchEvent(new Event('change')); });
            tabs.appendChild(tab);
        });
        var field = el('div', 'assistant-context-search');
        var glass = el('span', 'assistant-context-search-icon'); glass.setAttribute('aria-hidden', 'true');
        glass.innerHTML = CTX_SVG + '<circle cx="7" cy="7" r="4.25"/><path d="m10.2 10.2 3.3 3.3"/></svg>';
        var search = el('input'); search.id = 'assistantContextSearch'; search.type = 'search'; search.placeholder = 'Search context…'; search.maxLength = 200;
        search.setAttribute('aria-label', 'Search context'); search.autocomplete = 'off';
        field.append(glass, search);
        var status = el('p', 'assistant-context-status'); status.id = 'assistantContextStatus'; status.setAttribute('role', 'status');
        var choices = el('div', 'assistant-context-choices');
        var composer = panel.querySelector('.assistant-input-row');
        var actions = composer.querySelector('.assistant-composer-actions');
        picker.append(head, tabs, kinds, field, status, choices);
        composer.appendChild(picker);
        // Keep the search field stationary as results change. In short sheets
        // the picker can cover the draft, leaving the composer actions reachable.
        function fitPicker() {
            if (picker.hidden) return;
            var top = panel.getBoundingClientRect().top + 8;
            var draft = composer.getBoundingClientRect().top;
            var edge = Math.min(actions.getBoundingClientRect().top, Math.max(draft, top + 288));
            picker.style.bottom = 'calc(100% + ' + (8 + draft - edge) + 'px)';
            picker.style.maxHeight = Math.max(0, edge - top - 8) + 'px';
        }
        var resize = new ResizeObserver(fitPicker);
        resize.observe(panel);
        resize.observe(composer);
        syncContextKinds();
        var pickReport, previousKind;
        function load() {
            clearTimeout(contextTimer);
            ++contextSerial; if (contextAbort) contextAbort.abort();
            if (picker.hidden || document.hidden) return;
            if (kinds.value === 'work' && !sessionId) { choices.replaceChildren(); status.textContent = 'Start a conversation to select its work.'; return; }
            var serial = contextSerial, controller = contextAbort = new AbortController();
            var params = new URLSearchParams({ purpose: purpose(), conversation: sessionId || '', kind: kinds.value, q: search.value });
            var timer = setTimeout(function () { controller.abort(); }, 15000);
            choices.replaceChildren(); status.textContent = 'Loading choices…';
            ensureSession(controller.signal).then(function (sid) { params.set('conversation', sid); return _fetch(API_BASE + '/context?' + params, { signal: controller.signal, cache: 'no-store' }); }).then(function (r) { if (!r.ok) throw new Error('unavailable'); return r.json(); }).then(function (j) {
                if (serial !== contextSerial || controller.signal.aborted || picker.hidden) return;
                var rows = Array.isArray(j.results) ? j.results.slice(0, 500) : [];
                var emptyLabel = search.value.trim() ? 'No matching context.' : ('No ' + (kinds.value === 'report' ? 'reports' : kinds.value === 'source' ? 'data sources' : 'work') + ' available.');
                status.textContent = rows.length ? (j.searchable || j.pagination && (j.pagination.more || j.pagination.has_next)) ? 'Keep typing to narrow the choices.' : '' : emptyLabel;
                rows.forEach(function (r) {
                    var ref = { kind: r.kind || kinds.value, id: String(r.id || ''), revision: r.revision };
                    if (r.work_id) ref.work_id = r.work_id;
                    if (!validRef(ref) || !ref.id) return;
                    ref.label = r.label || r.title || ref.id;
                    var attached = contextRefs.some(function (c) { return c.kind === ref.kind && c.id === ref.id; });
                    var button = el('button', 'assistant-context-choice'); button.type = 'button'; button.dataset.kind = ref.kind;
                    var text = el('span', 'assistant-context-choice-text'); text.appendChild(el('span', 'assistant-context-choice-label', ref.label));
                    if (r.detail) text.appendChild(el('span', 'assistant-context-choice-detail', ' · ' + r.detail));
                    var check = el('span', 'assistant-context-choice-check'); check.setAttribute('aria-hidden', 'true'); if (attached) check.innerHTML = CTX_CHECK;
                    button.append(contextIcon(ref.kind, 'assistant-context-choice-icon'), text, check);
                    if (attached) button.setAttribute('aria-pressed', 'true');
                    button.addEventListener('click', function () {
                        if (serial !== contextSerial || picker.hidden) return;
                        if (pickReport) pickReport(ref);
                        else if (addContext(ref)) { invalidateContext(); input().focus(); }
                    });
                    choices.appendChild(button);
                });
            }).catch(function (e) {
                if (serial !== contextSerial || picker.hidden) return;
                if (e.code === 'chat_limit_reached') { status.textContent = ''; appendCapacityBanner(e.message); }
                else status.textContent = 'Context is unavailable. Your message and existing references are preserved.';
            }).finally(function () { clearTimeout(timer); if (contextAbort === controller) contextAbort = null; });
        }
        openContextPicker = function (trigger, onReport) {
            if (sessionLoading) return;
            var wasOpen = contextTrigger === trigger;
            invalidateContext();
            if (wasOpen) return;
            if (pickReport) kinds.value = previousKind;
            if (kinds.selectedOptions[0].hidden) kinds.value = 'report';
            previousKind = kinds.value;
            pickReport = onReport;
            var reportOnly = !!pickReport, label = reportOnly ? 'Choose a report' : 'Add context';
            if (reportOnly) kinds.value = 'report';
            tabs.hidden = reportOnly;
            titleText.textContent = label;
            picker.setAttribute('aria-label', label);
            search.placeholder = reportOnly ? 'Search reports…' : 'Search context…';
            search.setAttribute('aria-label', reportOnly ? 'Search reports' : 'Search context');
            if (reportOnly) search.value = '';
            syncContextKinds();
            contextTrigger = trigger;
            picker.hidden = false;
            fitPicker();
            trigger.setAttribute('aria-expanded', 'true');
            search.focus({ preventScroll: true });
            load();
        };
        byId('assistantAddContext').addEventListener('click', function () { openContextPicker(this); });
        search.addEventListener('input', function () {
            ++contextSerial; if (contextAbort) contextAbort.abort();
            choices.replaceChildren(); status.textContent = 'Loading choices…';
            clearTimeout(contextTimer); contextTimer = setTimeout(load, 400);
        });
        kinds.addEventListener('change', function () { syncContextKinds(); load(); });
        picker.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeContextPicker(); return; }
            if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
            var rows = Array.from(choices.querySelectorAll('button')), at = rows.indexOf(document.activeElement);
            if (!rows.length || at < 0 && e.target !== search) return;
            e.preventDefault();
            if (at < 0) rows[e.key === 'ArrowDown' ? 0 : rows.length - 1].focus();
            else if (e.key === 'ArrowUp' && at === 0) search.focus();
            else rows[Math.min(rows.length - 1, at + (e.key === 'ArrowDown' ? 1 : -1))].focus();
        });
        byId('assistantAddContext').addEventListener('keydown', function (e) { if (e.key === 'Escape' && !picker.hidden) { e.preventDefault(); e.stopPropagation(); invalidateContext(); } });
        document.addEventListener('pointerdown', function (e) {
            if (picker.hidden || !e.target.isConnected || picker.contains(e.target) || contextTrigger && contextTrigger.contains(e.target)) return;
            invalidateContext();
        }, true);
        document.addEventListener('visibilitychange', function () { if (document.hidden) invalidateContext(); });
    }
    function workReference(workId, revision, label, chart, isCurrent, options) {
        invalidateContext();
        var serial = contextSerial, sid = sessionId, controller = contextAbort = new AbortController();
        var timer = setTimeout(function () { controller.abort(); }, 15000);
        var params = new URLSearchParams({ purpose: purpose(), conversation: sid, kind: 'work', q: workId });
        return _fetch(API_BASE + '/context?' + params, { signal: controller.signal, cache: 'no-store' }).then(function (r) {
            if (!r.ok) throw new Error('Selected work context is unavailable.'); return r.json();
        }).then(function (j) {
            if (serial !== contextSerial || sid !== sessionId || controller.signal.aborted || isCurrent && !isCurrent()) throw new Error('Selection changed.');
            var row = (j.results || []).find(function (r) { return r.kind === 'work' && r.work_id === workId && r.revision === revision; });
            if (!row || !validRef(row) || options && options.report && row.output_kind !== 'report') {
                throw new Error(options && options.report
                    ? 'Open the current report version before sending a request about it.'
                    : 'This preview is not the current authorized work revision. Open the current version before attaching an element.');
            }
            var ref = Object.assign(wireRef(row), { label: label, chart: chart, work_id: row.work_id });
            if (options && options.attach === false) return ref;
            if (!addContext(ref)) throw new Error('Remove a context reference before selecting another work item.');
            if (chart) _chart = chart;
            return ref;
        }).finally(function () { clearTimeout(timer); if (contextAbort === controller) contextAbort = null; });
    }
    function widgetDraftKey() { var actor = document.querySelector('[data-console-actor]'); return 'trellum-assistant-draft:' + (availabilityActor || (actor ? actor.dataset.consoleActor : 'report')) + ':' + purposeKey() + ':' + (sessionId || storedSession() || 'new'); }
    function saveWidgetDraft() { if (workspace || !document.querySelector('[data-console-actor]')) return; try { sessionStorage.setItem(widgetDraftKey(), JSON.stringify({ text: input().value.slice(0, 16000), refs: contextRefs })); } catch (e) {} }
    function restoreWidgetDraft() { if (!document.querySelector('[data-console-actor]')) return; try { var d = JSON.parse(sessionStorage.getItem(widgetDraftKey()) || '{}'); input().value = d.text || ''; contextRefs = (d.refs || []).filter(validRef).slice(0, 8); paintContext(); autosize(); } catch (e) {} }
    function setPurposeLabel() {
        if (workspace) return;
        var text = purpose() === 'report_qa' ? 'Report questions' : 'Portal assistant';
        panel.setAttribute('aria-label', text); panel.querySelector('.assistant-title').textContent = text;
        panel.querySelector('.assistant-sub').textContent = purpose() === 'report_qa' ? 'Private questions about this report · read only' : 'Studio and page help';
        ask.querySelector('span').textContent = text;
        var kinds = byId('assistantContextKind');
        Array.from(kinds.options).forEach(function (o) { o.hidden = o.value === 'work' && purpose() !== 'workspace' || o.value === 'source' && purpose() === 'report_qa'; });
        if (kinds.selectedOptions[0].hidden) kinds.value = 'report';
        syncContextKinds();
        var shell = document.querySelector('[data-console-workspace-url]'), edit = byId('assistantEditWorkspace');
        if (!edit && shell) {
            edit = el('button', '', 'Edit in AI workspace'); edit.id = 'assistantEditWorkspace'; edit.type = 'button';
            panel.querySelector('.assistant-header').appendChild(edit);
            edit.addEventListener('click', handoff);
        }
        if (edit) edit.hidden = purpose() !== 'report_qa';
    }

    function handoff() {
        var button = byId('assistantEditWorkspace'), shell = document.querySelector('[data-console-workspace-url]');
        if (!shell || purpose() !== 'report_qa' || !available || button.disabled) return;
        button.disabled = true;
        var controller = new AbortController(), serial = _sessionSerial, expectedReport = _contextReport, written = false;
        var timer = setTimeout(function () { controller.abort(); }, 15000);
        ensureSession(controller.signal).then(function (sid) {
            var params = new URLSearchParams({ purpose: 'report_qa', conversation: sid, kind: 'report', q: expectedReport });
            return _fetch(API_BASE + '/context?' + params, { signal: controller.signal, cache: 'no-store' }).then(function (r) { if (!r.ok) throw new Error('unavailable'); return r.json(); }).then(function (j) {
                if (serial !== _sessionSerial || expectedReport !== _contextReport || controller.signal.aborted) throw new Error('changed');
                var ref = (j.results || []).find(function (r) { return r.kind === 'report' && r.report === expectedReport; });
                if (!ref || !validRef(ref)) throw new Error('unavailable');
                written = true;
                return _fetch(API_BASE + '/sessions/' + sid + '/handoff', { method: 'POST', signal: controller.signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ report_ref: wireRef(ref) }) });
            });
        }).then(function (r) { if (!r.ok) return r.json().then(function (j) { throw httpError(r.status, j); }); return r.json(); }).then(function (s) {
            if (serial !== _sessionSerial || expectedReport !== _contextReport || controller.signal.aborted || s.purpose !== 'workspace' || !s.id) return;
            saveWidgetDraft();
            var target = new URL(shell.dataset.consoleWorkspaceUrl, location.origin); target.searchParams.set('conversation', s.id); location.assign(target.pathname + target.search);
        }).catch(function (e) {
            if (serial !== _sessionSerial || expectedReport !== _contextReport) return;
            if (e.code === 'chat_limit_reached') appendCapacityBanner(e.message);
            else appendErrorBanner(written ? 'Workspace handoff outcome unconfirmed. Check AI workspace before starting another handoff.' : 'This report cannot be opened for authoring with your current access. Your question draft is preserved.');
        })
            .finally(function () { clearTimeout(timer); button.disabled = false; });
    }

    // ── Layout: dock / overlay / sheet ─────────────────────────────────

    function mode() {
        var w = window.innerWidth;
        return w <= BP_SHEET ? 'sheet' : 'overlay';
    }
    function isOpen() { return panel.classList.contains('assistant-open'); }
    function clampW(w) { return Math.max(W_MIN, Math.min(W_MAX, w)); }
    var panelW = clampW(parseInt(lsGet(LS_WIDTH), 10) || W_DEFAULT);

    var _notifiedPad = '';
    // notify=true dispatches a window resize when the page's reserved width
    // changed so charts (Chart.js responsive) reflow into the new canvas.
    // Skipped during a drag; the pointerup applies it once.
    function applyLayout(notify) {
        if (workspace) return;
        var m = mode(), open = isOpen();
        panel.classList.toggle('assistant-dock', m === 'dock');
        panel.classList.toggle('assistant-sheet', m === 'sheet');
        panel.style.width = m === 'sheet' ? '' : panelW + 'px';
        var pad = (open && m === 'dock') ? panelW + 'px' : '';
        document.body.style.paddingRight = pad;
        document.body.style.setProperty('--assistant-w', pad || '0px');
        // Body scroll is locked while the sheet is up (CSS on this class).
        document.body.classList.toggle('assistant-sheet-open', open && m === 'sheet');
        pill.classList.toggle('assistant-hidden', open);
        if (notify && pad !== _notifiedPad) {
            _notifiedPad = pad;
            window.dispatchEvent(new Event('resize'));
        }
    }

    var _opener = null;
    function setExpanded(open) {
        ask.setAttribute('aria-expanded', open ? 'true' : 'false');
        pill.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    function openPanel(opener) {
        if (isOpen()) return;
        _opener = opener || document.activeElement;
        panel.classList.add('assistant-open');
        lsSet(LS_OPEN, '1');
        // Phone back button closes the sheet: push one history entry while it
        // is up. ponytail: url_sync.js's replaceState(null) can wipe this
        // state when filters change mid-chat, after which back is a no-op.
        if (mode() === 'sheet' && !(history.state && history.state.assistantSheet)) {
            try {
                history.pushState(Object.assign({}, history.state || {}, {
                    assistantSheet: true
                }), '');
            } catch (e) {}
        }
        applyLayout(true);
        setExpanded(true);
        input().focus();
        pollSourceSoon(); readVisiblePrivateResults();
    }

    // getClientRects, not offsetParent: the latter is null for the fixed pill
    // even when it is on screen.
    function visible(e) { return !!(e && e.isConnected && e.getClientRects().length); }

    function closePanel(fromPop) {
        if (workspace) return;
        if (!isOpen()) return;
        toggleHistory(false);
        invalidateContext();
        pauseSource();
        if (_resultAbort) _resultAbort.abort();
        panel.classList.remove('assistant-open', 'assistant-tall');
        lsSet(LS_OPEN, '0');
        applyLayout(true);
        setExpanded(false);
        if (!fromPop && history.state && history.state.assistantSheet) {
            try { history.back(); } catch (e) {}
        }
        // Focus returns to whatever opened the panel; the header button is
        // hidden on phones, so fall back to the pill there.
        var back = [_opener, ask, pill].filter(visible)[0];
        if (back) back.focus();
    }

    function togglePanel(opener) {
        if (isOpen()) closePanel(); else openPanel(opener);
    }

    // Report pages: in front of the Options menu. report_menu.js mounts
    // Options as firstChild whenever a sibling widget registers — possibly
    // after us — so keep watching and stay in front of it.
    function placeAsk() {
        var right = document.querySelector('.fw-header-right');
        var tools = document.querySelector('.shell-tools, .tl-console-header');
        if (right) {
            ask.classList.add('assistant-ask-fw');
            var put = function () {
                var opt = byId('fwOptionsWrap');
                if (opt) {
                    if (ask.parentNode !== right || ask.nextSibling !== opt) right.insertBefore(ask, opt);
                } else if (ask.parentNode !== right) {
                    right.insertBefore(ask, right.firstChild);
                }
            };
            put();
            new MutationObserver(put).observe(right, { childList: true });
        } else if (tools) {
            ask.classList.add('assistant-ask-shell');
            // The console header reserves a slot for the button (and its
            // unavailable entry) so mounting never moves the other items.
            var slot = tools.querySelector('[data-console-assistant-slot]');
            var account = tools.querySelector('.tl-console-account');
            if (slot) slot.appendChild(ask);
            else tools.insertBefore(ask, account || null);
        } else {
            // ponytail: page without a header cluster — pin it top-right.
            ask.classList.add('assistant-ask-float');
            document.body.appendChild(ask);
        }
    }

    function workspaceIntent() {
        try { return workspace ? (new URLSearchParams(window.location.search).get('intent') || '') : ''; }
        catch (e) { return ''; }
    }
    var _captures = [], _captureAbort = null, _capturePoll = null, _capturePollSerial = 0;
    function makeCaptureUuid() {
        if (S && S.uuid) return S.uuid();
        if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
        return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
            var r = Math.random() * 16 | 0;
            return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
        });
    }
    function clearCaptures() {
        ++_capturePollSerial;
        if (_capturePoll) { clearTimeout(_capturePoll); _capturePoll = null; }
        if (_captureAbort) { _captureAbort.abort(); _captureAbort = null; }
        _captures = [];
        paintCaptures();
    }
    function paintCaptures() {
        var tray = byId('assistantCaptureChips');
        if (!tray) return;
        tray.replaceChildren();
        if (!_captures.length) { tray.hidden = true; return; }
        tray.hidden = false;
        _captures.forEach(function (c) {
            var ps = (c.provenance_summary && typeof c.provenance_summary === 'object') ? c.provenance_summary : {};
            var displayLabel = c.label || c.stem_hint || 'Capture';
            var chip = el('div', 'assistant-capture-chip');
            chip.dataset.captureId = String(c.id || '');
            chip.dataset.captureState = String(c.state || '');
            if (c.state === 'ready' && c.image_url) {
                var img = document.createElement('img');
                img.className = 'assistant-capture-chip-thumb';
                img.src = c.image_url;
                img.alt = displayLabel;
                img.width = 44;
                img.height = 30;
                chip.appendChild(img);
            }
            var body = el('div', 'assistant-capture-chip-body');
            var title = el('strong', '', displayLabel);
            var metaParts = [];
            if (ps.badge) metaParts.push(ps.badge);
            if (ps.report_name && ps.report_name !== c.label) metaParts.push(ps.report_name);
            if (c.state === 'accepted' || c.state === 'running') metaParts.push('Processing…');
            else if (c.state === 'failed' || c.state === 'unconfirmed') metaParts.push(c.message || 'Capture failed');
            else if (c.state === 'data_expired' || c.data_expired_at) metaParts.push('Expired');
            else if (c.bound) metaParts.push('Used in draft');
            var meta = el('small', '', metaParts.join(' · '));
            body.append(title, meta);
            if (typeof c.note === 'string' && c.note.trim()) {
                var noteEl = el('span', 'assistant-capture-chip-note', c.note.trim());
                noteEl.title = c.note.trim();
                body.appendChild(noteEl);
            }
            chip.appendChild(body);
            var del = el('button', 'assistant-capture-chip-x', '×');
            del.type = 'button';
            del.disabled = !!c.bound;
            del.title = c.bound ? 'Included in a saved draft' : 'Remove evidence';
            del.setAttribute('aria-label', (c.bound ? 'Locked evidence: ' : 'Remove evidence: ') + (c.label || c.stem_hint || 'capture'));
            del.addEventListener('click', function () {
                if (c.bound || !sessionId) return;
                del.disabled = true;
                var sid = String(sessionId);
                _fetch(API_BASE + '/sessions/' + encodeURIComponent(sid) + '/captures/' + encodeURIComponent(c.id), {
                    method: 'DELETE'
                }).then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        if (!r.ok) throw new Error((j && j.error) || 'Could not remove evidence.');
                        return j;
                    });
                }).then(function () {
                    if (String(sessionId) === sid) loadCaptures(sid);
                }).catch(function (err) {
                    if (String(sessionId) === sid) del.disabled = !!c.bound;
                    appendErrorBanner((err && err.message) || 'Could not remove evidence.');
                });
            });
            chip.appendChild(del);
            tray.appendChild(chip);
        });
    }
    function loadCaptures(sid) {
        if (!canAuthorWorkspace || !sid) return;
        if (_capturePoll) { clearTimeout(_capturePoll); _capturePoll = null; }
        if (_captureAbort) _captureAbort.abort();
        var controller = _captureAbort = new AbortController();
        var pollSerial = ++_capturePollSerial;
        var targetSid = String(sid);
        _fetch(API_BASE + '/sessions/' + encodeURIComponent(targetSid) + '/captures', {
            signal: controller.signal
        }).then(function (r) {
            if (!r.ok) return null;
            return r.json();
        }).then(function (j) {
            if (!j || controller.signal.aborted || String(sessionId) !== targetSid || pollSerial !== _capturePollSerial) return;
            _captures = Array.isArray(j.captures) ? j.captures : [];
            paintCaptures();
            if (_captures.some(function (c) { return c.state === 'accepted' || c.state === 'running'; }) && !document.hidden) {
                _capturePoll = setTimeout(function () {
                    if (String(sessionId) === targetSid && pollSerial === _capturePollSerial && panel.isConnected && !document.hidden) {
                        loadCaptures(targetSid);
                    }
                }, 600);
            }
        }).catch(function () {});
    }
    function uploadCaptureFile(file) {
        if (!file || !workspace) return;
        if (file.size > 2000000) {
            appendErrorBanner('Capture file exceeds the 2 MiB upload limit.');
            return;
        }
        var attachBtn = byId('assistantAttachEvidence');
        if (attachBtn) attachBtn.disabled = true;
        file.text().then(function (raw) {
            var parsed;
            try { parsed = JSON.parse(raw); } catch (e) { throw new Error('Invalid JSON in capture file.'); }
            if (!parsed || typeof parsed !== 'object' || parsed.format !== 'trellum-analysis-capture' || !parsed.image || !parsed.image.data_base64) {
                throw new Error('Only .trellum-capture.json analysis capture files are supported.');
            }
            return ensureSession().then(function (sid) {
                return _fetch(API_BASE + '/sessions/' + encodeURIComponent(sid) + '/captures', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ operation_uuid: makeCaptureUuid(), origin: 'import', payload: parsed })
                }).then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        if (!r.ok) throw new Error((j && j.error) || 'Could not attach capture file.');
                        return { sid: sid, capture: j };
                    });
                });
            });
        }).then(function (res) {
            loadCaptures(res.sid);
            if (workspaceUI && workspaceUI.refresh) workspaceUI.refresh();
        }).catch(function (err) {
            appendErrorBanner((err && err.message) || 'Could not attach capture file.');
        }).finally(function () {
            if (attachBtn && attachBtn.isConnected) attachBtn.disabled = false;
        });
    }

    function mount() {
        function bindReplyBar() {
            var clearBtn = byId('assistantReplyClear');
            if (clearBtn) clearBtn.addEventListener('click', function () { clearReplyTo(); input().focus({ preventScroll: true }); });
            var jumpEl = byId('assistantReplyJump');
            if (jumpEl) jumpEl.addEventListener('click', function () { if (_replyTo) jumpToAssistantIndex(_replyTo.index); });
        }
        if (workspace) {
            panel.setAttribute('role', 'region');
            panel.setAttribute('aria-label', 'Conversation');
            panel.classList.add('assistant-open');
            panel.querySelectorAll('.assistant-resize, .assistant-grab, .assistant-header, .assistant-history').forEach(function (node) { node.remove(); });
            workspace.querySelector('[data-assistant-mount]').appendChild(panel);
            mountContextPicker();
            bindReplyBar();
            if (canAuthorWorkspace && workspaceIntent() === 'analysis') {
                input().placeholder = 'Describe the finding or analysis you want to build…';
            }
            var attachBtn = byId('assistantAttachEvidence');
            var captureFile = byId('assistantCaptureFile');
            if (attachBtn && captureFile) {
                attachBtn.addEventListener('click', function () { captureFile.click(); });
                captureFile.addEventListener('change', function () {
                    var chosen = captureFile.files && captureFile.files[0];
                    captureFile.value = '';
                    if (chosen) uploadCaptureFile(chosen);
                });
            }
            document.addEventListener('visibilitychange', function () {
                if (!panel.isConnected) return;
                if (document.hidden) {
                    if (_capturePoll) { clearTimeout(_capturePoll); _capturePoll = null; }
                } else if (sessionId && _captures.some(function (c) { return c.state === 'accepted' || c.state === 'running'; })) {
                    loadCaptures(sessionId);
                }
            });
            byId('assistantSend').addEventListener('click', send);
            input().addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(true); }
                else if (ev.key === 'Escape' && !input().value && _replyTo) { ev.preventDefault(); ev.stopPropagation(); clearReplyTo(); }
            });
            document.addEventListener('keydown', function (ev) {
                if (ev.key !== 'Escape') return;
                var picker = byId('assistantContextPicker');
                if (picker && !picker.hidden) { ev.preventDefault(); ev.stopPropagation(); closeContextPicker(); }
            });
            input().addEventListener('input', function () { autosize(); captureClarificationDraft(); });
            return;
        }
        placeAsk();
        document.body.appendChild(pill);
        document.body.appendChild(panel);
        mountContextPicker();
        bindReplyBar();

        window.addEventListener('trellum:assistant-context', function (ev) {
            var detail = ev.detail || {};
            var changed = (detail.report || null) !== _contextReport;
            var label = pill.querySelector('span');
            if (label) label.textContent = detail.report
                ? 'Ask about this report' : 'Ask about this studio';
            if (changed) {
                saveWidgetDraft();
                _chart = null;
                resetSession();
                contextRefs = []; paintContext();
            }
            _contextReport = detail.report || null;
            _hostedDocument = detail.document || null;
            if (available && _hostedDocument) mountSectionAsks(_hostedDocument);
            if (changed) { restoreWidgetDraft(); restoreSession(); refreshAvailability(); setPurposeLabel(); }
        });

        ask.addEventListener('click', function () { togglePanel(ask); });
        pill.addEventListener('click', function () { openPanel(pill); });
        byId('assistantClose').addEventListener('click', function () { closePanel(); });
        byId('assistantTall').addEventListener('click', function () {
            var tall = panel.classList.toggle('assistant-tall');
            this.title = tall ? 'Shrink' : 'Expand';
            this.setAttribute('aria-label', this.title);
            this.setAttribute('aria-pressed', tall ? 'true' : 'false');
        });
        byId('assistantNew').addEventListener('click', function () { toggleHistory(false); newSession(); });
        byId('assistantHistory').addEventListener('click', function () { toggleHistory(); });
        document.addEventListener('click', function (ev) {
            if (!historyPop().hidden && !historyPop().contains(ev.target) && !byId('assistantHistory').contains(ev.target)) toggleHistory(false);
        });
        byId('assistantSend').addEventListener('click', send);
        input().addEventListener('keydown', function (ev) {
            if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
                ev.preventDefault();
                send(true);
            } else if (ev.key === 'Escape' && !input().value && _replyTo) {
                ev.preventDefault();
                ev.stopPropagation();
                clearReplyTo();
            }
        });
        input().addEventListener('input', function () { autosize(); captureClarificationDraft(); });

        document.addEventListener('keydown', function (ev) {
            var shortcut = ev.key === '/' && (ev.ctrlKey || ev.metaKey) && !ev.altKey;
            if (ev.defaultPrevented || (!shortcut && ev.key !== 'Escape')) return;
            if (document.body.matches('.tl-console-drawer-open, .tl-console-report-modal')
                    || document.querySelector('body > [aria-modal="true"].open, dialog[open]')) return;
            if (shortcut) {
                ev.preventDefault();
                togglePanel(ask);
            } else if (ev.key === 'Escape' && isOpen()) {
                ev.preventDefault();
                var picker = byId('assistantContextPicker');
                if (picker && !picker.hidden) { closeContextPicker(); }
                else if (!historyPop().hidden) {
                    toggleHistory(false);
                    byId('assistantHistory').focus({ preventScroll: true });
                }
                else closePanel();
            }
        });
        window.addEventListener('resize', function () { applyLayout(true); });
        window.addEventListener('popstate', function () {
            if (!(history.state && history.state.assistantSheet)) closePanel(true);
        });
        window.addEventListener('pageshow', function (ev) {
            if (ev.persisted) refreshAvailability();
        });

        // Left-edge drag handle: 360–560px, remembered across pages.
        var handle = byId('assistantResize');
        handle.addEventListener('pointerdown', function (ev) {
            if (mode() === 'sheet') return;
            ev.preventDefault();
            handle.setPointerCapture(ev.pointerId);
            panel.classList.add('assistant-resizing');
            var right = panel.getBoundingClientRect().right;
            function move(e) { panelW = clampW(right - e.clientX); applyLayout(false); }
            function up() {
                handle.removeEventListener('pointermove', move);
                handle.removeEventListener('pointerup', up);
                panel.classList.remove('assistant-resizing');
                lsSet(LS_WIDTH, String(panelW));
                applyLayout(true);
            }
            handle.addEventListener('pointermove', move);
            handle.addEventListener('pointerup', up);
        });

        // Sheet: swipe down on the header closes.
        var hdr = byId('assistantHeader'), _ty = null;
        hdr.addEventListener('touchstart', function (e) { _ty = e.touches[0].clientY; }, { passive: true });
        hdr.addEventListener('touchend', function (e) {
            if (_ty !== null && mode() === 'sheet' && e.changedTouches[0].clientY - _ty > 60) closePanel();
            _ty = null;
        });
    }

    function byId(id) { return document.getElementById(id); }
    function messages() { return byId('assistantMessages'); }
    function input() { return byId('assistantInput'); }

    function autosize() {
        var t = input();
        t.style.height = 'auto';
        t.style.height = Math.min(t.scrollHeight, 110) + 'px';
        // Scrollbar only when the content genuinely exceeds the max height.
        t.style.overflowY = t.scrollHeight > 110 ? 'auto' : 'hidden';
    }

    // Empty state: intro line plus the server's page-aware suggestions as
    // chips (click = send); the two generic hints when it sent none.
    var _suggestions = [];
    function pageQuery() {
        return '?purpose=' + purpose() + '&path=' + encodeURIComponent(contextPath())
            + '&title=' + encodeURIComponent((_hostedDocument && _hostedDocument.title) || document.title || '');
    }
    function contextPath() {
        var hostedPath = _hostedDocument && _hostedDocument.location
            && _hostedDocument.location.pathname;
        return hostedPath || window.location.pathname;
    }
    var availabilityPoller = null;
    function refreshSuggestions() { refreshAvailability(); }
    function refreshAvailability() {
        if (availabilityPoller && document.hidden) { availabilityPoller.pause(); return; }
        if (availabilityPoller) { availabilityPoller.pause(); availabilityPoller.resume(); }
    }
    function showWorkspaceRuntime(runtime) {
        var label = workspace && document.getElementById('workspaceChatRuntime');
        if (label && (runtime === 'trellum' || runtime === 'opencode')) {
            label.hidden = false;
            label.textContent = 'Runtime · ' + (runtime === 'opencode' ? 'OpenCode' : 'Trellum');
        }
    }
    function startAvailability() {
        var actor = workspace || document.querySelector('[data-console-actor]');
        var identity = actor && (workspace ? actor.dataset.assistantUser : actor.dataset.consoleActor);
        var availabilityView = null;
        availabilityActor = identity || null;
        function current() {
            if (!panel.isConnected) { availabilityPoller.stop(); return false; }
            if (!actor) return true;
            if (!actor.isConnected) { availabilityPoller.stop(); return false; }
            if (identity !== (workspace ? actor.dataset.assistantUser : actor.dataset.consoleActor)) {
                available = false; revokeVisible(); availabilityPoller.stop(); return false;
            }
            return true;
        }
        function apply(j) {
            if (j.actor_id) availabilityActor = String(j.actor_id);
            available = !!j.available;
            if (typeof j.deadline_s === 'number') _deadline = j.deadline_s;
            setSessionLoading(sessionLoading);
            var region = byId('assistantAvailability');
            var reason = available ? '' : j.reason || 'AI is unavailable. Your draft is preserved.';
            var settingsUrl = !available && j.can_configure && j.settings_url === '/orgs/' + _ctx[1] + '/settings/assistant' ? j.settings_url : '';
            var setupLabel = settingsUrl ? j.configured ? 'AI settings' : 'Set up AI' : '';
            var view = JSON.stringify([reason, settingsUrl, setupLabel]);
            region.hidden = available;
            if (view !== availabilityView) {
                var setupFocused = region.contains(document.activeElement), link = null;
                region.replaceChildren();
                if (!available) region.appendChild(el('span', '', reason));
                if (settingsUrl) {
                    link = el('a', 'assistant-setup', setupLabel);
                    link.href = settingsUrl; region.appendChild(link);
                }
                availabilityView = view;
                if (setupFocused) (link || input()).focus({ preventScroll: true });
            }
            if (workspace) {
                if (!busy) showWorkspaceRuntime(j.workspace_runtime);
                if (typeof j.repository_state === 'string') {
                    updateRepositoryState(j.repository_state, j.repository_settings_url);
                } else if (j.can_author_workspace === false) downgradeWorkspace();
                canDraftReport = !!(canAuthorWorkspace && j.can_draft_report);
                workspace.classList.toggle('can-draft-report', canDraftReport || (repositoryBlocked() && j.can_offer_draft_report));
                return;
            }
            setStudioLabel(j);
            ask.title = available ? 'Ask the AI assistant (Ctrl+/)' : j.reason || 'AI is unavailable; open your saved conversation';
            // History and the editable composer remain reachable during outages.
            ask.classList.remove('assistant-hidden');
            applyLayout(true);
            if (!available) return;
            var suggestions = Array.isArray(j.suggestions) ? j.suggestions.filter(function (q) { return typeof q === 'string'; }).slice(0, 3) : [];
            var suggestionsChanged = JSON.stringify(suggestions) !== JSON.stringify(_suggestions);
            _suggestions = suggestions;
            if (typeof j.deadline_s === 'number') _deadline = j.deadline_s;
            var hint = messages().querySelector('.assistant-empty');
            if (hint && suggestionsChanged) {
                var focusedQuestion = hint.contains(document.activeElement) ? document.activeElement.textContent : null;
                hint.remove(); appendEmptyHint();
                if (focusedQuestion !== null) {
                    var replacement = Array.from(messages().querySelectorAll('.assistant-chip')).find(function (chip) { return chip.textContent === focusedQuestion; });
                    (replacement || input()).focus({ preventScroll: true });
                }
            }
            else if (!messages().children.length) appendEmptyHint();
            mountSectionAsks();
            if (_hostedDocument) mountSectionAsks(_hostedDocument);
            applyLayout(true);
        }
        availabilityPoller = window.TrellumActions.createPoller({
            intervalMs: 15000, maxIntervalMs: 60000, timeoutMs: 10000,
            isCurrent: current,
            read: function (observation) {
                if (!current()) return Promise.reject(new Error('Chat surface changed'));
                return _fetch(API_BASE + '/available' + pageQuery(), { signal: observation.signal, cache: 'no-store' }).then(function (r) {
                    if (!r.ok) { var e = new Error('Availability read failed'); e.status = r.status; throw e; }
                    return r.json();
                }).then(function (j) { if (!j || typeof j.available !== 'boolean') throw new Error('Invalid availability'); return j; });
            },
            onStatus: apply,
            onError: function (e) {
                if ([401, 403, 404].indexOf(e.status) >= 0) {
                    if (workspace) downgradeWorkspace();
                    revokeVisible();
                }
                apply({ available: false, reason: [401, 403, 404].indexOf(e.status) >= 0 ? 'Your access changed. Open Chat again to continue.' : 'Could not check AI availability. Reconnecting automatically; your draft is preserved.' });
            }
        });
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) { availabilityPoller.pause(); available = false; setSessionLoading(sessionLoading); }
            else refreshAvailability();
        });
        window.addEventListener('focus', refreshAvailability);
        window.addEventListener('pagehide', function () { availabilityPoller.pause(); });
        window.addEventListener('pageshow', refreshAvailability);
        availabilityPoller.start();
        if (document.hidden) availabilityPoller.pause();
    }
    function downgradeWorkspace() {
        if (!workspace || !workspace.dataset.repositoryState) return;
        updateRepositoryState('', null);
        input().placeholder = 'Type your message…';
        workspace.classList.remove('can-draft-report');
    }
    function appendEmptyHint(intro) {
        var hint = el('div', 'assistant-empty');
        if (workspace) {
            if (!canAuthorWorkspace) {
                hint.textContent = intro || 'Ask about reports and data you can access.';
                if (!repositoryBlocked()) hint.appendChild(el('p', 'assistant-empty-capabilities',
                    'Chat can show tables and charts. Creating, editing, and publishing saved reports requires developer access.'));
                messages().appendChild(hint);
                return;
            }
            hint.textContent = intro || (workspaceIntent() === 'analysis'
                ? 'Attach captured charts or ask the assistant to create an analysis article or presentation.'
                : 'What would you like to do?');
            messages().appendChild(hint);
            return;
        }
        hint.innerHTML = intro || ('Hi! I can help you find the right report, ' +
            'explain what a chart shows, or pull numbers from the data.');
        if (_suggestions.length) {
            var chips = el('div', 'assistant-chips');
            _suggestions.slice(0, 3).forEach(function (q) {
                var c = el('button', 'assistant-chip', q);
                c.type = 'button';
                c.addEventListener('click', function () { input().value = q; send(); });
                chips.appendChild(c);
            });
            hint.appendChild(chips);
        } else {
            hint.insertAdjacentHTML('beforeend', '<br><br>Try: <i>“which report shows payer churn?”</i> or ' +
                '<i>“how was revenue last week?”</i>');
        }
        messages().appendChild(hint);
    }

    var _scrollRaf = 0, _scrollSmooth = false;
    function cancelScrollDown() {
        _scrollSmooth = false;
        if (_scrollRaf && typeof window.cancelAnimationFrame === 'function') {
            window.cancelAnimationFrame(_scrollRaf);
        }
        _scrollRaf = 0;
    }
    function isNearBottom(m) {
        if (!m) m = messages();
        return _scrollSmooth || !m || (m.scrollHeight - m.scrollTop - m.clientHeight) <= 80;
    }
    function scrollDown(force, opts) {
        var m = messages();
        if (!m || (force === false && !isNearBottom(m))) return;
        cancelScrollDown();
        var reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (opts && opts.smooth && !reduced && typeof window.requestAnimationFrame === 'function') {
            var startTarget = Math.max(0, m.scrollHeight - m.clientHeight);
            var startDiff = startTarget - m.scrollTop;
            if (startDiff > 2 && startDiff <= 900) {
                _scrollSmooth = true;
                var step = function () {
                    _scrollRaf = 0;
                    var box = messages();
                    if (!box) { _scrollSmooth = false; return; }
                    var target = Math.max(0, box.scrollHeight - box.clientHeight);
                    var remain = target - box.scrollTop;
                    if (Math.abs(remain) <= 1.5 || remain < 0) {
                        box.scrollTop = target;
                        _scrollSmooth = false;
                        return;
                    }
                    box.scrollTop += Math.max(2, remain * 0.34);
                    _scrollRaf = window.requestAnimationFrame(step);
                };
                _scrollRaf = window.requestAnimationFrame(step);
                return;
            }
        }
        m.scrollTop = m.scrollHeight;
        if (typeof window.requestAnimationFrame === 'function') {
            _scrollRaf = window.requestAnimationFrame(function () {
                _scrollRaf = 0;
                var box = messages();
                if (box) box.scrollTop = box.scrollHeight;
            });
        }
    }
    function markLive(node) {
        if (!node) return node;
        node.dataset.live = '1';
        var clear = function () { delete node.dataset.live; };
        node.addEventListener('animationend', clear, { once: true });
        setTimeout(clear, 340);
        return node;
    }

    // ── Minimal markdown renderer (links, tables, code, bold/italic) ──

    function escapeHtml(s) {
        return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }
    function attr(s) { return escapeHtml(String(s)).replace(/"/g, '&quot;'); }

    // Only links back into this portal become anchors; anything pointing at
    // another host stays plain text.
    function sameOrigin(href) {
        try { return new URL(href, window.location.href).origin === window.location.origin; }
        catch (e) { return false; }
    }

    function inlineMd(s) {
        // Protect literal Markdown punctuation before interpreting formatting.
        // Answer evidence uses these escapes for source values and labels.
        var literals = [], tokens = [];
        s = s.replace(/[\u0000\u0001]/g, '\uFFFD').replace(/\\([\\`*_{}\[\]()#+.!|~><&-])/g, function (_, ch) {
            literals.push(escapeHtml(ch));
            return '\u0000' + (literals.length - 1) + '\u0000';
        });
        // Protect inline code spans first so URL syntax inside backticks stays literal.
        s = s.replace(/`([^`]+)`/g, function (_, code) {
            tokens.push('<code>' + escapeHtml(code) + '</code>');
            return '\u0001' + (tokens.length - 1) + '\u0001';
        });
        // Parse and validate Markdown links on raw URLs so query ampersands are escaped once.
        s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (_, label, href) {
            if (!/^(https?:)?\//.test(href) || !sameOrigin(href)) return label;
            var safeLabel = escapeHtml(label)
                .replace(/\u0001(\d+)\u0001/g, function (_, index) { return tokens[Number(index)]; })
                .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
                .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
            tokens.push('<a href="' + attr(href) + '" target="_blank" rel="noopener">' + safeLabel + '</a>');
            return '\u0001' + (tokens.length - 1) + '\u0001';
        });
        s = escapeHtml(s);
        s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
        s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
        s = s.replace(/\u0001(\d+)\u0001/g, function (_, index) { return tokens[Number(index)]; });
        return s.replace(/\u0000(\d+)\u0000/g, function (_, index) { return literals[Number(index)]; });
    }

    function renderMarkdown(md) {
        var lines = md.split('\n');
        var html = [];
        var i = 0;
        while (i < lines.length) {
            var line = lines[i];
            if (/^```/.test(line)) {
                var code = [];
                i++;
                while (i < lines.length && !/^```/.test(lines[i])) code.push(lines[i++]);
                i++;
                html.push('<pre>' + escapeHtml(code.join('\n')) + '</pre>');
                continue;
            }
            if (/^\s*\|/.test(line)) {
                var rows = [];
                while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
                html.push(renderTable(rows));
                continue;
            }
            if (/^#{1,4}\s/.test(line)) {
                html.push('<p><strong>' + inlineMd(line.replace(/^#{1,4}\s/, '')) + '</strong></p>');
                i++;
                continue;
            }
            if (/^\s*[-*]\s/.test(line)) {
                var items = [];
                while (i < lines.length && /^\s*[-*]\s/.test(lines[i])) {
                    items.push('<li>' + inlineMd(lines[i].replace(/^\s*[-*]\s/, '')) + '</li>');
                    i++;
                }
                html.push('<ul style="margin:4px 0 8px 18px;padding:0">' + items.join('') + '</ul>');
                continue;
            }
            var para = [];
            while (i < lines.length && lines[i].trim() !== '' &&
                   !/^(```|\s*\||#{1,4}\s|\s*[-*]\s)/.test(lines[i])) {
                para.push(lines[i++]);
            }
            if (para.length) html.push('<p>' + inlineMd(para.join(' ')) + '</p>');
            while (i < lines.length && lines[i].trim() === '') i++;
        }
        return html.join('');
    }

    // "1,234", "€1.24M", "+4.2%", "−0.8pt", "38 410" — a cell that is one
    // number with optional currency/sign/unit dressing.
    function isNumeric(c) {
        return /^[-+−]?[€$£¥]?\s?\d[\d.,\s]*\s?(%|[kKmMbB]|pts?|x)?$/.test(c.trim());
    }

    function renderTable(rows) {
        var cells = rows.map(function (r) {
            var parts = [], cell = '', escaped = false, delimiter = false;
            r = r.trim();
            for (var i = 0; i < r.length; i++) {
                delimiter = r[i] === '|' && !escaped;
                if (delimiter) { parts.push(cell.trim()); cell = ''; }
                else cell += r[i];
                escaped = r[i] === '\\' ? !escaped : false;
            }
            parts.push(cell.trim());
            if (r[0] === '|') parts.shift();
            if (delimiter) parts.pop();
            return parts;
        });
        var body = cells.filter(function (r) {
            return !r.every(function (c) { return /^:?-{2,}:?$/.test(c); });
        });
        if (!body.length) return '';
        var numCols = body[0].map(function (_, ci) {
            var seen = 0, nums = 0;
            for (var ri = 1; ri < body.length; ri++) {
                var rawCell = (body[ri][ci] || '').trim();
                if (!rawCell) continue;
                seen++;
                var lit = rawCell.replace(/\\([\\`*_{}\[\]()#+.!|~><&-])/g, '$1');
                if (isNumeric(lit)) nums++;
            }
            return seen > 0 && nums === seen;
        });
        var out = '<div class="assistant-md-table"><table><thead><tr>';
        out += body[0].map(function (c, ci) { return (numCols[ci] ? '<th class="num">' : '<th>') + inlineMd(c) + '</th>'; }).join('');
        out += '</tr></thead><tbody>';
        for (var r = 1; r < body.length; r++) {
            out += '<tr>' + body[r].map(function (c) {
                var literal = c.replace(/\\([\\`*_{}\[\]()#+.!|~><&-])/g, '$1');
                return (isNumeric(literal) ? '<td class="num">' : '<td>') + inlineMd(c) + '</td>';
            }).join('') + '</tr>';
        }
        return out + '</tbody></table></div>';
    }

    // ── Message rendering ──────────────────────────────────────────────

    var _toolLabels = {
        list_reports: 'Browsing the report catalog',
        get_report_details: 'Inspecting a report',
        query_report_data: 'Reading report data',
        read_doc: 'Reading documentation',
        list_data_sources: 'Checking available data sources',
        suggest_source_access_request: 'Preparing access request card',
        describe_source: 'Inspecting data source schema',
        query_source: 'Running an exploratory query',
        compare_source_periods: 'Comparing periods in the data source',
        fetch_api_source: 'Reading API data source',
        read_tabular_source: 'Reading tabular data source',
        list_metrics: 'Checking approved metrics',
        get_metric_definition: 'Reading metric definition',
        query_metric: 'Running an approved calculation',
        render_chart: 'Building an inline chart',
        ask_clarification: 'Preparing options',
        list_alerts: 'Checking alerts',
        get_alert: 'Inspecting an alert',
        check_repo_changes: 'Checking repository changes',
        private_source_guidance: 'Reading report guidance',
        list_private_work: 'Reading work in this chat',
        list_private_revisions: 'Reading private versions',
        read_private_revision: 'Reading a private draft',
        create_private_source: 'Saving a private draft',
        copy_private_report: 'Copying a private report',
        rename_private_report: 'Renaming a private report',
        edit_private_report: 'Editing the selected report',
        append_private_source: 'Updating a private draft',
        run_private_source: 'Building private work',
        configure_data_source: 'Proposing a data source change',
        test_data_source: 'Proposing a connection test',
        run_report: 'Proposing a build',
        publish_repo_changes: 'Proposing a publish',
        create_alert: 'Proposing an alert',
        update_alert: 'Proposing an alert change'
    };

    function clearEmptyHint() {
        var hints = messages().querySelectorAll('.assistant-empty');
        hints.forEach(function (h) { h.remove(); });
    }

    var _REVIEW_PREFIX = 'Assistant analysis (model assessment; referenced values rendered from evidence):\n\n';
    var _REVIEW_SPLIT = '\n\nInterpretation (model assessment): ';
    var _CLARIFY_PREFIX = 'Clarification (assistant-authored):\n\n';

    function assistantPresentationText(text) {
        var legacyExplanation = 'Assistant explanation (not independently verified):\n\n';
        return typeof text === 'string' && text.indexOf(legacyExplanation) === 0
            ? text.slice(legacyExplanation.length) : text;
    }

    function renderAssistantHtml(text) {
        text = assistantPresentationText(text);
        if (typeof text === 'string' && text.indexOf(_CLARIFY_PREFIX) === 0) {
            return '<div class="assistant-clarify-tag">Clarification needed</div>'
                + renderMarkdown(assistantPresentationText(text.slice(_CLARIFY_PREFIX.length)));
        }
        if (typeof text === 'string' && text.indexOf(_REVIEW_PREFIX) === 0) {
            var splitAt = text.indexOf(_REVIEW_SPLIT, _REVIEW_PREFIX.length);
            if (splitAt > _REVIEW_PREFIX.length) {
                var mainBody = text.slice(_REVIEW_PREFIX.length, splitAt);
                var trailer = text.slice(splitAt + 2);
                return renderMarkdown(mainBody)
                    + '<details class="assistant-review-details">'
                    + '<summary class="assistant-review-summary">Analysis notes &amp; checks</summary>'
                    + '<div class="assistant-review-body">' + renderMarkdown(trailer) + '</div>'
                    + '</details>';
            }
        }
        return renderMarkdown(text);
    }

    function speakerMessage(role, text) {
        var d = el('div', 'assistant-msg ' + role);
        d.appendChild(el('div', 'assistant-speaker', role === 'user' ? 'You' : 'Trellum'));
        var body = el('div', 'assistant-message-body');
        if (role === 'user') body.textContent = text;
        else body.innerHTML = renderAssistantHtml(text);
        d.appendChild(body);
        return d;
    }
    var _replyTo = null, _replyFlashTimer = null;
    function replySnippet(md) {
        var text = String(md || '')
            .replace(/^Assistant (?:analysis|explanation|summary)[^:\n]*:\s*/i, '')
            .replace(/```[\s\S]*?```/g, ' [code] ')
            .replace(/`([^`]+)`/g, '$1')
            .replace(/[*_~#>|]+/g, ' ')
            .replace(/\s+/g, ' ')
            .trim();
        return text.length > 260 ? text.slice(0, 259) + '…' : text;
    }
    function jumpToAssistantIndex(index) {
        if (typeof index !== 'number' || index < 0) return;
        var target = messages().querySelectorAll('.assistant-msg.assistant')[index];
        if (!target) return;
        var reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (typeof target.scrollIntoView === 'function') {
            target.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'center' });
        }
        messages().querySelectorAll('.assistant-msg.is-reply-target').forEach(function (n) { n.classList.remove('is-reply-target'); });
        target.classList.add('is-reply-target');
        clearTimeout(_replyFlashTimer);
        _replyFlashTimer = setTimeout(function () { target.classList.remove('is-reply-target'); }, 1200);
    }
    function syncReplyButtons() {
        messages().querySelectorAll('.assistant-msg.assistant').forEach(function (m, i) {
            var b = m.querySelector('.assistant-reply');
            if (b) b.setAttribute('aria-pressed', _replyTo && _replyTo.index === i ? 'true' : 'false');
        });
    }
    function setReplyTo(index, md, opts) {
        var excerpt = (opts && typeof opts.excerpt === 'string' && opts.excerpt.trim()) ? opts.excerpt.trim() : replySnippet(md);
        if (!excerpt || typeof index !== 'number' || index < 0) return;
        _replyTo = { index: index, excerpt: excerpt };
        if (opts && typeof opts.chartIndex === 'number') _replyTo.chartIndex = opts.chartIndex;
        if (opts && typeof opts.pointIndex === 'number') _replyTo.pointIndex = opts.pointIndex;
        if (opts && typeof opts.seriesIndex === 'number') _replyTo.seriesIndex = opts.seriesIndex;
        var bar = byId('assistantReplyBar'), ex = byId('assistantReplyExcerpt');
        if (ex) ex.textContent = excerpt;
        if (bar) bar.hidden = false;
        syncReplyButtons();
        input().focus({ preventScroll: true });
    }
    function clearReplyTo() {
        _replyTo = null;
        var bar = byId('assistantReplyBar'), ex = byId('assistantReplyExcerpt');
        if (bar) bar.hidden = true;
        if (ex) ex.textContent = '';
        syncReplyButtons();
    }
    function appendUser(text, replyTo, opts) {
        clearEmptyHint();
        var d = speakerMessage('user', text);
        if (replyTo && typeof replyTo.excerpt === 'string' && replyTo.excerpt.trim()) {
            var q = el('button', 'assistant-reply-quote');
            q.type = 'button';
            q.title = 'Jump to original response';
            q.setAttribute('aria-label', 'Replying to assistant: ' + replyTo.excerpt);
            var qi = el('span', 'assistant-reply-quote-icon');
            qi.setAttribute('aria-hidden', 'true');
            qi.innerHTML = ICON_REPLY;
            var qt = el('span', 'assistant-reply-quote-text');
            qt.appendChild(el('strong', '', 'Replying to assistant: '));
            qt.appendChild(document.createTextNode(replyTo.excerpt));
            q.append(qi, qt);
            q.addEventListener('click', function () { jumpToAssistantIndex(replyTo.index); });
            d.insertBefore(q, d.querySelector('.assistant-message-body'));
        }
        var historical = !!(opts && opts.historical);
        if (!historical) markLive(d);
        messages().appendChild(d);
        scrollDown(true, historical ? undefined : { smooth: true });
        return d;
    }
    function draftFromAnswer(msgEl, request) {
        if (!canAuthorWorkspace || busy || _source || sessionLoading || !sessionId || !available) return;
        var index = turnIndex(msgEl), field = input();
        if (index < 0 || !msgEl.dataset.md) return;
        setReplyTo(index, msgEl.dataset.md);
        if (field.value.indexOf(request) === -1) {
            field.value = request + (field.value ? '\n\n' + field.value : '');
            field.dispatchEvent(new Event('input', { bubbles: true }));
            autosize();
        }
        field.focus({ preventScroll: true });
    }
    function mountCharts(msgEl, charts, opts) {
        if (!msgEl || !Array.isArray(charts) || !charts.length || !window.TrellumAssistantCharts) return;
        var stick = isNearBottom();
        var live = !!(opts && opts.live);
        var scrollOpts = live ? { smooth: true } : undefined;
        window.TrellumAssistantCharts.mount(msgEl, charts, {
            canBuildReport: canAuthorWorkspace || repositoryBlocked(),
            onReply: function (detail) {
                var idx = turnIndex(msgEl);
                setReplyTo(idx, msgEl.dataset.md || '', detail || {});
            },
            onBuildReport: function (chart, trigger) {
                if (!allowRepositoryAction('build', trigger)) return;
                var title = chart && chart.title ? String(chart.title) : 'this chart';
                draftFromAnswer(msgEl, 'Build an interactive report from this chart: ' + title);
            },
            onRendered: function () {
                if (stick) scrollDown(true, scrollOpts);
            }
        });
        if (live) markLive(msgEl.querySelector('.assistant-inline-charts'));
        if (stick) scrollDown(true, scrollOpts);
    }
    function appendAssistant(mdText, charts) {
        var d = speakerMessage('assistant', mdText);
        messages().appendChild(d); decorate(d, mdText);
        if (Array.isArray(charts) && charts.length) mountCharts(d, charts);
        scrollDown(); return d;
    }

    // The server forwards the model's text in chunks as it is produced. They
    // belong to ONE reply, so they accumulate into one bubble that re-renders
    // as it grows -- appending a bubble per chunk would shred a sentence into
    // dozens of blocks. closeAssistant() ends the bubble at every boundary
    // that starts new prose: a tool call, the end of the turn, an error.
    var _live = null, _liveMd = '', _liveRaf = 0;

    function _flushAssistantDelta() {
        _liveRaf = 0;
        if (!_live) return;
        var stick = isNearBottom();
        _live.querySelector('.assistant-message-body').innerHTML = renderAssistantHtml(_liveMd);
        if (stick) scrollDown(true, { smooth: true });
    }

    function appendAssistantDelta(text) {
        if (!_live) {
            var stick = isNearBottom();
            _live = speakerMessage('assistant', '');
            markLive(_live);
            _live.setAttribute('aria-busy', 'true');
            _liveMd = '';
            messages().appendChild(_live);
            if (stick) scrollDown(true, { smooth: true });
        }
        _liveMd += text;
        if (typeof window.requestAnimationFrame === 'function') {
            if (!_liveRaf) _liveRaf = window.requestAnimationFrame(_flushAssistantDelta);
        } else {
            _flushAssistantDelta();
        }
    }

    function closeAssistant() {
        if (_liveRaf && typeof window.cancelAnimationFrame === 'function') {
            window.cancelAnimationFrame(_liveRaf);
            _liveRaf = 0;
        }
        if (_live) {
            var stick = isNearBottom();
            if (_liveMd) {
                _live.querySelector('.assistant-message-body').innerHTML = renderAssistantHtml(_liveMd);
                decorate(_live, _liveMd);
            }
            _live.removeAttribute('aria-busy');
            if (stick) scrollDown(true, { smooth: true });
        }
        _live = null;
        _liveMd = '';
    }

    var _activeWork = null, _workTickTimer = null;

    function formatWorkDuration(seconds) {
        if (seconds == null || !isFinite(seconds) || seconds < 0) return '';
        if (seconds < 1) return '<1s';
        var total = Math.round(seconds);
        if (total < 60) return total + 's';
        var mins = Math.floor(total / 60);
        var secs = total % 60;
        return secs ? mins + 'm ' + secs + 's' : mins + 'm';
    }

    function stopWorkTicker() {
        if (_workTickTimer) { clearInterval(_workTickTimer); _workTickTimer = null; }
    }

    function updateWorkSummary(work, working) {
        if (!work) return;
        var label = work.querySelector('.assistant-turn-work-label');
        var meta = work.querySelector('.assistant-turn-work-meta');
        var body = work.querySelector('.assistant-turn-work-body');
        work.classList.toggle('is-working', !!working);
        var elapsed = work._startedAt != null ? Math.max(0, (Date.now() - work._startedAt) / 1000) : work._durationSec;
        if (working) {
            var dur = formatWorkDuration(elapsed);
            if (label) label.textContent = dur && elapsed >= 1 ? 'Working… · ' + dur : 'Working…';
            if (meta) meta.textContent = work._liveNote || '';
            return;
        }
        var qCount = body ? body.querySelectorAll('[data-source-query]').length : 0;
        var tCount = body ? body.querySelectorAll('.assistant-tool').length : 0;
        var parts = [];
        if (qCount) parts.push(qCount + (qCount === 1 ? ' query' : ' queries'));
        if (tCount && !qCount) parts.push(tCount + (tCount === 1 ? ' step' : ' steps'));
        else if (tCount > qCount) parts.push((tCount - qCount) + ((tCount - qCount) === 1 ? ' step' : ' steps'));
        var durText = formatWorkDuration(elapsed);
        if (label) label.textContent = durText ? 'Worked for ' + durText : (parts.length ? 'Activity' : 'Worked');
        if (meta) meta.textContent = parts.join(' · ');
    }

    function ensureTurnWork(opts) {
        opts = opts || {};
        if (_activeWork && _activeWork.isConnected) {
            if (opts.liveNote) _activeWork._liveNote = opts.liveNote;
            if (opts.working !== undefined) updateWorkSummary(_activeWork, opts.working);
            return _activeWork;
        }
        var work = el('details', 'assistant-turn-work');
        work.dataset.turnWork = '1';
        if (opts.working) markLive(work);
        var sum = el('summary', 'assistant-turn-work-summary');
        sum.appendChild(el('span', 'assistant-turn-work-dot'));
        sum.appendChild(el('span', 'assistant-turn-work-label', opts.working ? 'Working…' : 'Activity'));
        var chev = el('span', 'assistant-turn-work-chevron', '›');
        chev.setAttribute('aria-hidden', 'true');
        sum.appendChild(chev);
        sum.appendChild(el('span', 'assistant-turn-work-meta', opts.liveNote || ''));
        var body = el('div', 'assistant-turn-work-body');
        work.append(sum, body);
        work._startedAt = opts.working ? (opts.startedAt || Date.now()) : null;
        work._durationSec = opts.durationSec != null ? opts.durationSec : null;
        work._liveNote = opts.liveNote || '';
        var m = messages();
        var thinking = m.querySelector('.assistant-thinking');
        if (thinking && thinking.parentNode === m) m.insertBefore(work, thinking);
        else m.appendChild(work);
        _activeWork = work;
        updateWorkSummary(work, !!opts.working);
        if (opts.working) {
            stopWorkTicker();
            _workTickTimer = setInterval(function () {
                if (!_activeWork || !_activeWork.isConnected || !_activeWork.classList.contains('is-working')) {
                    stopWorkTicker();
                    return;
                }
                if (!document.hidden) updateWorkSummary(_activeWork, true);
            }, 1000);
        }
        return work;
    }

    function finishTurnWork(durationSec) {
        stopWorkTicker();
        if (!_activeWork) return;
        if (durationSec != null) {
            _activeWork._startedAt = null;
            _activeWork._durationSec = durationSec;
        } else if (_activeWork._startedAt != null) {
            _activeWork._durationSec = Math.max(0, (Date.now() - _activeWork._startedAt) / 1000);
            _activeWork._startedAt = null;
        }
        updateWorkSummary(_activeWork, false);
        _activeWork = null;
    }

    function existingToolChipInTurn(name) {
        var host = _activeWork && _activeWork.isConnected ? _activeWork.querySelector('.assistant-turn-work-body') : messages();
        var node = host.lastElementChild;
        var prevNonThinking = null;
        while (node) {
            if (node.classList.contains('assistant-msg') && node.classList.contains('user')) break;
            if (!node.classList.contains('assistant-thinking')) {
                if (!prevNonThinking) prevNonThinking = node;
                if (name === 'private_source_guidance' && node.classList.contains('assistant-tool') && node.dataset.tool === name) {
                    return node;
                }
            }
            node = node.previousElementSibling;
        }
        if (prevNonThinking && prevNonThinking.classList.contains('assistant-tool') && prevNonThinking.dataset.tool === name) {
            return prevNonThinking;
        }
        return null;
    }

    function appendTool(name, id, opts) {
        opts = opts || {};
        var label = (_toolLabels[name] || name) + (opts.done ? '' : '…');
        var stick = !opts.historical && isNearBottom();
        if (!opts.historical) {
            byId('assistantActivity').hidden = false;
            byId('assistantActivity').textContent = (_toolLabels[name] || 'Working') + '…';
        }
        var work = ensureTurnWork({ working: !opts.historical, liveNote: opts.historical ? '' : ((_toolLabels[name] || 'Working') + '…'), startedAt: _turnStartedAt || Date.now() });
        var body = work.querySelector('.assistant-turn-work-body');
        var existing = existingToolChipInTurn(name);
        if (existing) {
            existing.classList.remove('done', 'error');
            if (opts.done) existing.classList.add(opts.isError ? 'error' : 'done');
            existing.lastChild.textContent = label + (opts.done && opts.isError ? ' hit a problem' : '');
            if (id) existing.dataset.id = id;
            updateWorkSummary(work, !opts.historical);
            if (stick) scrollDown(true, !opts.historical ? { smooth: true } : undefined);
            return existing;
        }
        var d = el('div', 'assistant-tool' + (opts.done ? (opts.isError ? ' error' : ' done') : ''));
        if (!opts.historical) markLive(d);
        d.innerHTML = SPARK + '<span></span>';
        d.lastChild.textContent = label + (opts.done && opts.isError ? ' hit a problem' : '');
        d.dataset.tool = name;
        if (id) d.dataset.id = id;
        body.appendChild(d);
        updateWorkSummary(work, !opts.historical);
        if (stick) scrollDown(true, !opts.historical ? { smooth: true } : undefined);
        return d;
    }

    // The chip a tool_result belongs to: the latest with that id, else the
    // latest with that name. Latest, because some providers reuse call ids
    // across turns and the result always belongs to the turn in progress.
    function toolChip(ev) {
        var m = messages();
        var esc = (S && S.escSel) || function (v) { return window.CSS && CSS.escape ? CSS.escape(String(v)) : String(v).replace(/["\\]/g, '\\$&'); };
        var all = ev.id ? m.querySelectorAll('.assistant-tool[data-id="' + esc(ev.id) + '"]') : [];
        if (!all.length && ev.name) all = m.querySelectorAll('.assistant-tool[data-tool="' + esc(ev.name) + '"]');
        return all[all.length - 1] || null;
    }

    // Server error codes → what the person can act on.
    function errorText(code, fallback) {
        if (code === 'deadline') {
            return (_deadline ? 'Stopped after ' + _deadline + ' seconds' : 'Stopped at the time limit') +
                ' — try a narrower question.';
        }
        if (code === 'busy') return 'A reply is still streaming in another tab.';
        return fallback || 'Something went wrong.';
    }

    function httpError(status, j) {
        var code = (j && j.code) || (status === 409 ? 'busy' : null);
        var e = new Error(errorText(code, (j && j.error) || ('request failed (' + status + ')')));
        e.code = code;
        e.status = status;
        return e;
    }
    function chatFailure(response) {
        return response.json().catch(function (error) {
            // Django and reverse proxies can reject a POST before it reaches the JSON endpoint.
            if (response.status === 403) {
                return {code: 'access_changed', error: 'Chat request refused (403). Check your sign-in and workspace access.'};
            }
            throw error;
        });
    }

    // A failed turn hands the question back: composer refilled, a banner
    // with Retry, and the orphaned bubble removed if nothing was answered.
    var NO_RETRY_CODES = [
        'new_conversation', 'report_context_changed', 'active_report_changed', 'access_changed',
        'identity_changed', 'continuation_unconfirmed', 'chat_action_receipt_unavailable',
        'turn_cancelled', 'turn_limit', 'budget', 'metering', 'unavailable', 'reply_unconfirmed'
    ];
    function failTurn(text, userEl, message, detail, code, retryTurn, preserveDraft) {
        if (!_gotText && userEl) userEl.remove();
        if (!preserveDraft && (!workspace || !input().value)) {
            input().value = text;
            input().dispatchEvent(new Event('input'));
        }
        if (code === 'chat_limit_reached' || code === 'chat_storage_full') { appendCapacityBanner(message); return; }
        if (code === 'storage_accounting_pending' || code === 'chat_payload_too_large' || code === 'chat_recovery_pending' || code === 'chat_tool_receipt_unavailable') { appendErrorBanner(message); return; }
        var d = el('div', 'assistant-error-banner');
        d.appendChild(el('span', null, message));
        if (detail) {
            // Org admins only (the server strips it for everyone else): the
            // technical line; malformed model arguments are not a settings issue.
            var dt = el('div', 'assistant-error-detail', detail + ' ');
            if (!/^tool_arguments:/.test(detail)) {
                var fix = el('a', null, 'Check the assistant settings \u2192');
                fix.href = '/orgs/' + _ctx[1] + '/settings/assistant';
                dt.appendChild(fix);
            }
            d.appendChild(dt);
        }
        if (!code || NO_RETRY_CODES.indexOf(code) < 0) {
            var retry = el('button', 'assistant-retry', 'Retry');
            retry.type = 'button';
            retry.addEventListener('click', function () {
                if (!d.isConnected || sessionLoading || decisionPending || busy || _source || activeReportSend || !available) return;
                d.remove();
                if (retryTurn) {
                    retryTurn();
                    return;
                }
                input().value = text;
                send();
            });
            d.appendChild(retry);
        }
        var stick = isNearBottom();
        var status = byId('assistantSystemStatus'); status.hidden = false; status.replaceChildren(d);
        if (stick) scrollDown(true);
    }

    function appendErrorBanner(text) {
        var stick = isNearBottom();
        var banner = el('div', 'assistant-error-banner', text);
        var status = byId('assistantSystemStatus'); status.hidden = false; status.replaceChildren(banner);
        if (stick) scrollDown(true);
        return banner;
    }

    function sourceContinuationError(session) {
        return session.interrupted_source_query_id
            ? 'The data source query finished. The model explanation was interrupted and was not retried.'
            : session.source_continuation_error;
    }

    function revealInterruptedQuery(queryId) {
        if (!queryId) return;
        var m = messages();
        var card = Array.from(m.querySelectorAll('[data-source-query]')).find(function (node) {
            return node.dataset.sourceQuery === queryId;
        });
        var header = card && card.querySelector('.assistant-source-disclosure[open] thead');
        if (!header || !header.getClientRects().length) return;
        var clipped = m.getBoundingClientRect().top - header.getBoundingClientRect().top;
        if (clipped > 0) {
            cancelScrollDown();
            m.scrollTop -= Math.ceil(clipped) + 6;
        }
    }

    function appendCapacityBanner(text) {
        var banner = appendErrorBanner(text + ' '), manage = el('a', null, 'Manage my chats');
        manage.href = '/orgs/' + _ctx[1] + '/my-chats';
        manage.target = '_blank'; manage.rel = 'noopener';
        banner.appendChild(manage);
    }

    // ── Proposed actions ──────────────────────────────────────────────
    // A mutating tool call never runs during the turn: the server writes a
    // proposal and the panel asks. The secrets an action declares are typed
    // here and posted straight to the approve endpoint -- they never enter
    // the conversation. The decision then goes back to the model as the
    // next user turn so it can carry on (re-test, report the queue, ...).
    function appendProposal(p) {
        if (purpose() === 'report_qa') return;
        var d = el('div', 'assistant-proposal');
        d.dataset.id = p.id;
        d.appendChild(el('div', 'assistant-proposal-title', 'Proposed action #' + p.id));
        d.appendChild(el('div', null, p.summary));
        var keys = Object.keys(p.arguments || {});
        if (keys.length) {
            var dl = el('dl');
            keys.forEach(function (k) {
                var row = el('div');
                row.appendChild(el('dt', null, k.replace(/_/g, ' ')));
                var v = p.arguments[k];
                row.appendChild(el('dd', null, Array.isArray(v) ? (v.join(', ') || '—') : String(v)));
                dl.appendChild(row);
            });
            d.appendChild(dl);
        }
        var inputs = [];
        (p.secret_fields || []).forEach(function (k) {
            var lab = el('label', null, k.replace(/_/g, ' '));
            var inp = el('input');
            inp.type = 'password';
            inp.name = k;
            inp.autocomplete = 'off';
            lab.appendChild(inp);
            d.appendChild(lab);
            inputs.push(inp);
        });
        var row = el('div', 'assistant-proposal-actions');
        var approve = el('button', 'assistant-approve', 'Approve');
        var reject = el('button', 'assistant-reject', 'Reject');
        approve.type = reject.type = 'button';
        row.appendChild(approve);
        row.appendChild(reject);
        d.appendChild(row);
        var status = el('div', 'assistant-proposal-status');
        d.appendChild(status);

        function settle(state, text) {
            d.dataset.status = state;
            d.classList.add('settled');
            approve.disabled = reject.disabled = true;
            inputs.forEach(function (i) { i.disabled = true; i.value = ''; });
            status.textContent = text || '';
        }
        var expires = p.expires_at ? new Date(p.expires_at) : null;
        if (p.status && p.status !== 'proposed') {
            settle(p.status, p.status.charAt(0).toUpperCase() + p.status.slice(1) + (p.result ? ' — ' + p.result : ''));
        } else if (expires && expires < new Date()) {
            settle('expired', 'Expired');
        } else {
            status.textContent = expires ? 'Waiting for your decision — expires ' + expires.toLocaleString() : 'Waiting for your decision';
            approve.disabled = reject.disabled = busy;  // released by setBusy(false)
        }

        function decide(action, body) {
            if (sessionLoading || decisionPending || busy) return;
            var serial = _sessionSerial;
            decisionPending = true;
            var controller = _decisionAbort = new AbortController();
            var timeout = setTimeout(function () { controller.abort(); }, 15000);
            approve.disabled = reject.disabled = true;
            _fetch(API_BASE + '/proposals/' + encodeURIComponent(p.id) + '/' + action, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body), signal: controller.signal
            }).then(function (r) {
                if (serial !== _sessionSerial) return;
                if (r.status === 401) throw AuthError();
                return r.json().then(function (j) {
                    if (serial !== _sessionSerial) return;
                    if (!r.ok) {
                        // Already decided or expired: the card follows the server.
                        if (j && j.status) { settle(j.status, j.error); return; }
                        throw httpError(r.status, j);
                    }
                    settle(j.status, j.message);
                    sendText(j.message);
                });
            }).catch(function (e) {
                if (serial !== _sessionSerial) return;
                if (e && e.isAuth) { revokeVisible(); appendLoginPrompt(); return; }
                if (workspace && (e.status === 403 || e.status === 404)) { revokeVisible(); appendErrorBanner(e.message); return; }
                if (!e.status) { settle('unconfirmed', 'Decision outcome unconfirmed. Reopen the conversation to check before trying again.'); return; }
                status.textContent = e.message || String(e);
                approve.disabled = reject.disabled = false;
            }).finally(function () {
                clearTimeout(timeout);
                if (serial === _sessionSerial) decisionPending = false;
                if (_decisionAbort === controller) _decisionAbort = null;
            });
        }
        approve.addEventListener('click', function () {
            var body = {};
            inputs.forEach(function (i) { if (i.value) body[i.name] = i.value; });
            decide('approve', body);
        });
        reject.addEventListener('click', function () {
            var reason = window.prompt('Reject this action. Why? (optional)', '');
            if (reason === null) return;
            decide('reject', { reason: reason });
        });
        messages().appendChild(d);
        scrollDown();
        return d;
    }

    // ── Restricted data source access requests ──────────────────────
    function appendSourceAccessCard(card) {
        if (!card || !card.datasource_name) return null;
        var d = el('div', 'assistant-source-access-card');
        d.dataset.sourceName = card.datasource_name;
        var approverText = card.approver_role === 'organization_admin'
            ? 'Organization Admin approval required'
            : 'Studio Admin approval required';
        var title = el('div', 'assistant-source-access-title');
        var heading = el('span', 'assistant-source-access-name', card.datasource_name);
        var scopeLabel = (card.scope === 'org' ? 'Organization' : 'Studio') + ' · ' + String(card.datasource_type || 'source').replace(/_/g, ' ');
        var chip = el('span', 'assistant-source-access-chip', scopeLabel);
        title.appendChild(heading);
        title.appendChild(chip);
        d.appendChild(title);

        if (card.description) {
            d.appendChild(el('div', 'assistant-source-access-desc', card.description));
        }
        if (!card.already_authorized && card.configure_url && sameOrigin(card.configure_url)) {
            d.dataset.status = 'configure';
            d.appendChild(el('div', 'assistant-source-access-role',
                'Your account needs explicit source authorization, even as an administrator. In AI settings, choose who may send this source data to the configured AI provider.'));
            var actions = el('div', 'assistant-source-access-actions');
            var configure = el('a', 'ui-btn primary', 'Configure AI access');
            configure.href = card.configure_url;
            configure.setAttribute('data-console-nav', '');
            actions.appendChild(configure);
            d.appendChild(actions);
            messages().appendChild(d);
            scrollDown();
            return d;
        }
        d.appendChild(el('div', 'assistant-source-access-role', approverText));

        var reasonLabel = el('label', 'assistant-source-access-reason-label', 'Reason for access (optional)');
        var reasonInput = el('input', 'assistant-source-access-reason');
        reasonInput.type = 'text';
        reasonInput.maxLength = 500;
        reasonInput.placeholder = 'Explain what data or report you need this source for…';
        reasonInput.value = card.suggested_reason || '';
        reasonLabel.appendChild(reasonInput);
        d.appendChild(reasonLabel);

        var row = el('div', 'assistant-source-access-actions');
        var requestBtn = el('button', 'assistant-approve', 'Request access');
        requestBtn.type = 'button';
        var cancelBtn = el('button', 'assistant-reject', 'Cancel request');
        cancelBtn.type = 'button';
        row.appendChild(requestBtn);
        row.appendChild(cancelBtn);
        d.appendChild(row);

        var status = el('div', 'assistant-source-access-status');
        status.setAttribute('role', 'status');
        d.appendChild(status);

        var pending = false;
        var currentCancelUrl = card.cancel_url || '';

        function renderState(state, note) {
            d.dataset.status = state;
            d.classList.remove('settled');
            if (state === 'approved') {
                d.classList.add('settled');
                reasonLabel.hidden = true;
                requestBtn.hidden = true;
                cancelBtn.hidden = true;
                status.textContent = 'Access granted — start a new question to query this source.';
                return;
            }
            if (state === 'pending') {
                reasonLabel.hidden = true;
                requestBtn.hidden = true;
                cancelBtn.hidden = !currentCancelUrl;
                cancelBtn.disabled = false;
                status.textContent = 'Request pending administrator review.';
                return;
            }
            if (state === 'denied' || state === 'revoked') {
                reasonLabel.hidden = false;
                reasonInput.disabled = false;
                requestBtn.hidden = false;
                requestBtn.disabled = false;
                requestBtn.textContent = 'Request access again';
                cancelBtn.hidden = true;
                status.textContent = state === 'revoked'
                    ? 'Previous access grant was revoked — request access again if still needed.'
                    : 'Previous request denied' + (note ? ' — ' + note : '.');
                return;
            }
            reasonLabel.hidden = false;
            reasonInput.disabled = false;
            requestBtn.hidden = false;
            requestBtn.disabled = false;
            requestBtn.textContent = 'Request access';
            cancelBtn.hidden = true;
            status.textContent = state === 'cancelled'
                ? 'Request cancelled.'
                : 'No data is exposed until an administrator approves access.';
        }

        renderState(card.already_authorized ? 'approved' : (card.request_status === 'approved' ? 'revoked' : (card.request_status || 'none')), card.decision_note || '');

        requestBtn.addEventListener('click', function () {
            if (pending || !card.request_url) return;
            var serial = _sessionSerial;
            pending = true;
            requestBtn.disabled = true;
            reasonInput.disabled = true;
            status.textContent = 'Submitting access request…';
            _fetch(card.request_url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    datasource_name: card.datasource_name,
                    reason: reasonInput.value.trim(),
                    session_id: card.session_id || sessionId || null,
                }),
            }).then(function (r) {
                if (serial !== _sessionSerial) return;
                if (r.status === 401) throw AuthError();
                return r.json().then(function (j) {
                    if (serial !== _sessionSerial) return;
                    if (!r.ok) {
                        var errMsg = (j && j.error) ? j.error : ('Request failed (' + r.status + ')');
                        if (r.status === 409) {
                            card.already_authorized = true;
                            renderState('approved');
                            return;
                        }
                        throw new Error(errMsg);
                    }
                    currentCancelUrl = j.cancel_url || '';
                    card.pending_request_id = j.id;
                    card.request_status = j.status || 'pending';
                    renderState('pending');
                });
            }).catch(function (e) {
                if (serial !== _sessionSerial) return;
                if (e && e.isAuth) { revokeVisible(); appendLoginPrompt(); return; }
                requestBtn.disabled = false;
                reasonInput.disabled = false;
                status.textContent = (e && e.message) ? e.message : 'Unable to submit request. Try again.';
            }).finally(function () {
                if (serial === _sessionSerial) pending = false;
            });
        });

        cancelBtn.addEventListener('click', function () {
            if (pending || !currentCancelUrl) return;
            var serial = _sessionSerial;
            pending = true;
            cancelBtn.disabled = true;
            status.textContent = 'Cancelling request…';
            _fetch(currentCancelUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            }).then(function (r) {
                if (serial !== _sessionSerial) return;
                if (r.status === 401) throw AuthError();
                return r.json().then(function (j) {
                    if (serial !== _sessionSerial) return;
                    if (!r.ok) throw new Error((j && j.error) ? j.error : ('Cancel failed (' + r.status + ')'));
                    currentCancelUrl = '';
                    card.pending_request_id = null;
                    card.request_status = 'cancelled';
                    renderState('cancelled');
                });
            }).catch(function (e) {
                if (serial !== _sessionSerial) return;
                if (e && e.isAuth) { revokeVisible(); appendLoginPrompt(); return; }
                cancelBtn.disabled = false;
                status.textContent = (e && e.message) ? e.message : 'Unable to cancel request.';
            }).finally(function () {
                if (serial === _sessionSerial) pending = false;
            });
        });

        messages().appendChild(d);
        scrollDown();
        return d;
    }

    // Session expired / never logged in: the panel says so and offers the
    // way back instead of failing silently.
    function appendLoginPrompt() {
        clearEmptyHint();
        var d = el('div', 'assistant-error-banner');
        d.innerHTML = 'Your session has expired. ' +
            '<a href="/login?next=' + encodeURIComponent(window.location.pathname) +
            '">Log in to the portal</a> to keep chatting.';
        var stick = isNearBottom();
        var status = byId('assistantSystemStatus'); status.hidden = false; status.replaceChildren(d);
        if (stick) scrollDown(true);
    }

    function AuthError() {
        var e = new Error('authentication required');
        e.isAuth = true;
        return e;
    }

    // ── Provenance: how the answer was assembled ──────────────────────
    // tool_result frames carry a provenance object (report, build, dataset,
    // filters, row counts…). They are collected per turn and rendered as one
    // collapsible footer under the turn's final answer.
    var _prov = [];

    function fmtWhen(v) {
        var d = typeof v === 'number' ? new Date(v < 1e12 ? v * 1000 : v) : new Date(v);
        return isNaN(d.getTime()) ? String(v) : d.toLocaleString();
    }
    function fmtVal(v) {
        if (v == null || v === '') return '';
        if (Array.isArray(v)) return v.map(fmtVal).join(', ');
        if (typeof v === 'object') {
            return Object.keys(v).map(function (k) { return k + '=' + fmtVal(v[k]); }).join(', ');
        }
        return String(v);
    }
    function provRow(label, html) {
        return html ? '<div><dt>' + label + '</dt><dd>' + html + '</dd></div>' : '';
    }

    function renderProvenance(target, provs) {
        (provs || []).filter(function (p) { return p && (p.kind === 'source_query' || p.kind === 'metric_query'); }).forEach(function (p) { renderSourceEvidence(p, { historical: true }); });
        provs = (provs || []).filter(function (p) { return !p || (p.kind !== 'source_query' && p.kind !== 'metric_query'); });
        provs = (provs || []).filter(function (p) { return p && typeof p === 'object'; });
        if (!target || !provs.length) return;
        // One report may be described by several tools in a turn; merge
        // them so the footer lists it once.
        var byReport = {}, order = [];
        provs.forEach(function (pv) {
            var k = String(pv.report || pv.report_name || order.length);
            if (!byReport[k]) { byReport[k] = {}; order.push(k); }
            Object.keys(pv).forEach(function (f) { if (pv[f] != null) byReport[k][f] = pv[f]; });
        });
        var body = '', badges = '', link = null;
        order.forEach(function (k) {
            var pv = byReport[k];
            var name = escapeHtml(String(pv.report_name || pv.report || ''));
            if (pv.link && sameOrigin(pv.link)) {
                link = link || pv.link;
                name = '<a href="' + attr(pv.link) + '" target="_blank" rel="noopener">' + name + '</a>';
            }
            body += provRow('Report', name);
            if (pv.built_at) body += provRow('Built', escapeHtml(fmtWhen(pv.built_at)));
            body += provRow('Dataset', escapeHtml(fmtVal(pv.dataset)));
            body += provRow('Filters', escapeHtml(fmtVal(pv.filters)));
            body += provRow('Date range', escapeHtml(fmtVal(pv.date_range)));
            // aggregate arrives as [{column, agg}] and group_by as a list;
            // either may be empty, in which case the row is left out.
            var aggs = (Array.isArray(pv.aggregate) ? pv.aggregate : [pv.aggregate]).map(function (a) {
                return a && typeof a === 'object' && a.agg ? a.agg + '(' + (a.column || '*') + ')' : fmtVal(a);
            }).filter(Boolean).join(', ');
            var by = fmtVal(pv.group_by);
            var agg = [aggs, by ? 'by ' + by : ''].filter(Boolean).join(' ');
            body += provRow('Aggregation', escapeHtml(agg));
            var rows = [
                pv.rows_returned != null ? pv.rows_returned + ' returned' : '',
                pv.rows_after != null ? pv.rows_after + ' after filters' : '',
                pv.rows_total != null ? pv.rows_total + ' total' : ''
            ].filter(Boolean).join(' · ');
            body += provRow('Rows', escapeHtml(rows));
            if (pv.mock) badges += '<span class="assistant-badge warn">Mock data</span>';
            var fails = pv.validation && Number(pv.validation.fail);
            if (fails) badges += '<span class="assistant-badge fail">' + fails + ' failing check' + (fails === 1 ? '' : 's') + '</span>';
        });
        if (!body && !badges) return;
        var d = el('details', 'assistant-prov');
        d.innerHTML = '<summary>How I got this</summary>' +
            (badges ? '<div class="assistant-badges">' + badges + '</div>' : '') +
            '<dl>' + body + '</dl>' +
            (link ? '<a class="assistant-prov-open" href="' + attr(link) + '" target="_blank" rel="noopener">Open in report →</a>' : '');
        // Above the Copy/Pin bar whether the answer is live or re-rendered
        // from history (where the bar is already there).
        var bar = target.querySelector('.assistant-actions');
        if (bar) target.insertBefore(d, bar); else target.appendChild(d);
    }

    function lastAnswer() {
        var all = messages().querySelectorAll('.assistant-msg.assistant');
        return all[all.length - 1] || null;
    }

    function hideActivity() {
        if (_source || (_sourceProgress && _sourceProgress.isConnected)) return;
        var act = byId('assistantActivity');
        if (act) { act.hidden = true; act.textContent = ''; }
    }

    var _thinkingEl = null;
    function showThinking() {
        if (_thinkingEl && _thinkingEl.isConnected) return;
        _thinkingEl = el('div', 'assistant-thinking');
        markLive(_thinkingEl);
        _thinkingEl.innerHTML = '<span>Thinking</span><span class="assistant-thinking-dots" aria-hidden="true"><i></i><i></i><i></i></span>';
        if (!(_sourceProgress && _sourceProgress.isConnected)) {
            byId('assistantActivity').hidden = false;
            byId('assistantActivity').textContent = 'Waiting for a reply…';
        }
        messages().appendChild(_thinkingEl);
        scrollDown(true, { smooth: true });
    }
    function hideThinking() {
        if (_thinkingEl) { _thinkingEl.remove(); _thinkingEl = null; }
        if (!busy && !_source && !(_sourceProgress && _sourceProgress.isConnected)) {
            var act = byId('assistantActivity');
            if (act) { act.hidden = true; act.textContent = ''; }
        }
    }

    // ── Backend plumbing ──────────────────────────────────────────────

    var creationAttempt = null, creationAttemptScope = null, creationPending = null;
    function creationStorageKey() {
        var actor = workspace || document.querySelector('[data-console-actor]');
        return 'trellum-chat-creation:' + (availabilityActor || (actor ? (workspace ? actor.dataset.assistantUser : actor.dataset.consoleActor) : 'report')) + ':' + purposeKey();
    }
    function creationKey() {
        var storageKey = creationStorageKey();
        if (creationAttempt && creationAttemptScope === storageKey) return creationAttempt;
        creationAttemptScope = storageKey; creationAttempt = null;
        try { creationAttempt = sessionStorage.getItem(storageKey); } catch (e) {}
        if (!creationAttempt) {
            var bytes = new Uint8Array(16); crypto.getRandomValues(bytes);
            creationAttempt = Array.from(bytes, function (value) { return value.toString(16).padStart(2, '0'); }).join('');
            try { sessionStorage.setItem(storageKey, creationAttempt); } catch (e) {}
        }
        return creationAttempt;
    }
    function forgetCreation() {
        creationAttempt = null; creationAttemptScope = null; creationPending = null;
        try { sessionStorage.removeItem(creationStorageKey()); } catch (e) {}
    }
    function ensureSession(signal) {
        if (sessionId) return Promise.resolve(sessionId);
        if (signal && signal.aborted) return Promise.reject(new DOMException('Aborted', 'AbortError'));
        var sessionSerial = _sessionSerial;
        if (!creationPending || creationPending.serial !== sessionSerial) {
            var key = creationKey();
            var sharedController = new AbortController();
            var entry = { serial: sessionSerial, controller: sharedController, waiters: 0, settled: false, promise: null };
            entry.promise = _fetch(API_BASE + '/sessions', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
                signal: sharedController.signal,
                body: JSON.stringify(Object.assign({ purpose: purpose() }, purpose() === 'report_qa' ? { report: _contextReport } : {}))
            })
                .then(function (r) {
                    if (r.status === 401) throw AuthError();
                    if (!r.ok) return chatFailure(r).then(function (j) { throw httpError(r.status, j); });
                    return r.json();
                })
                .then(function (s) {
                    if (sessionSerial !== _sessionSerial) {
                        if (entry.detachedTurn) { forgetCreation(); return s.id; }
                        throw new DOMException('Conversation changed', 'AbortError');
                    }
                    sessionId = s.id;
                    sessionScope = s.scope;
                    sessionReport = s.report;
                    storeSession(sessionId, sessionScope, sessionReport);
                    if (workspaceUI) workspaceUI.created(s); else saveWidgetDraft();
                    forgetCreation();
                    return sessionId;
                }).finally(function () {
                    entry.settled = true;
                    if (creationPending === entry) creationPending = null;
                });
            creationPending = entry;
        }
        var current = creationPending;
        current.waiters++;
        return new Promise(function (resolve, reject) {
            var done = false;
            function cleanup() {
                if (done) return;
                done = true;
                if (signal) signal.removeEventListener('abort', onAbort);
                current.waiters = Math.max(0, current.waiters - 1);
                if (current.waiters === 0 && !current.settled) {
                    current.controller.abort();
                    if (creationPending === current) creationPending = null;
                }
            }
            function onAbort() {
                cleanup();
                reject(new DOMException('Aborted', 'AbortError'));
            }
            if (signal) signal.addEventListener('abort', onAbort, { once: true });
            current.promise.then(function (sid) {
                cleanup();
                if (signal && signal.aborted) reject(new DOMException('Aborted', 'AbortError'));
                else resolve(sid);
            }, function (err) {
                cleanup();
                reject(err);
            });
        });
    }

    function restoreSession() {
        var stored = storedSession();
        if (!stored) return;
        loadSession(stored).catch(function (e) {
            if (e && e.isAuth) {
                appendLoginPrompt();
                return;
            }
            // Abandon a failed restoration in the contextual widget, so
            // the next send can start fresh even after a network failure.
            var m = sessionMap();
            Object.keys(m).forEach(function (k) { if (String(m[k]) === String(stored)) delete m[k]; });
            lsSet(LS_SESSION + '_v2', JSON.stringify(m));
            resetSession();
            contextRefs = []; paintContext(); saveWidgetDraft();
        });
    }

    var _sessionSerial = 0;
    var activeReportSend = null;
    function setSessionLoading(on) {
        sessionLoading = on;
        input().disabled = on;
        byId('assistantAddContext').disabled = on;
        var attach = byId('assistantAttachEvidence'); if (attach) attach.disabled = on;
        byId('assistantContextChips').querySelectorAll('button').forEach(function (chip) { chip.disabled = on; });
        byId('assistantSend').disabled = on || !!activeReportSend || (!available && !busy && !_source);
        panel.setAttribute('aria-busy', on ? 'true' : 'false');
    }
    function revokeVisible(opts) {
        resetSession(); contextRefs = []; paintContext(); input().value = ''; if (!workspace) saveWidgetDraft();
        if (window.TrellumAssistantCharts) window.TrellumAssistantCharts.destroyIn(messages());
        messages().innerHTML = '';
        if (workspaceUI && !(opts && opts.keepHistory)) workspaceUI.clearPrivateState();
        if (workspace) setSessionLoading(true);
    }
    function unansweredUserTurn(transcript) {
        if (!Array.isArray(transcript) || !transcript.length) return null;
        var lastUserIdx = -1;
        for (var i = transcript.length - 1; i >= 0; i--) {
            var e = transcript[i];
            if (e && e.role === 'user' && typeof e.content === 'string') {
                lastUserIdx = i;
                break;
            }
        }
        if (lastUserIdx < 0) return null;
        var hasWork = false;
        for (var j = lastUserIdx + 1; j < transcript.length; j++) {
            var item = transcript[j];
            if (!item) continue;
            if (item.private_result) hasWork = true;
            if (item.role === 'assistant') {
                var blocks = Array.isArray(item.content)
                    ? item.content
                    : [{ type: 'text', text: String(item.content || '') }];
                if (blocks.some(function (b) { return b && b.type === 'text' && String(b.text || '').trim(); })) {
                    return null;
                }
            }
        }
        return { hasWork: hasWork };
    }
    function clearIncompleteTurnNotices() {
        messages().querySelectorAll('.assistant-incomplete-turn').forEach(function (n) { n.remove(); });
    }
    function appendIncompleteTurnNotice(info) {
        clearIncompleteTurnNotices();
        var stick = isNearBottom();
        var note = el('div', 'assistant-incomplete-turn',
            info && info.interrupted
                ? 'The last reply was interrupted. Saved work is still available. You can try a follow-up here.'
                : info && info.hasWork
                ? 'The private work finished, but this turn ended before the assistant replied in chat. Send a follow-up to continue.'
                : 'This turn ended before the assistant replied in chat. Send a follow-up or ask again to continue.');
        note.setAttribute('role', 'status');
        messages().appendChild(note);
        if (stick) scrollDown(true);
        return note;
    }
    var _lastTranscriptSig = '';
    function transcriptSignature(session) {
        return JSON.stringify([session.id, session.alert_title || '', session.interrupted_source_query_id, session.transcript || []]);
    }
    var _inFlightTimer = null, _inFlightSid = null, _inFlightDelay = 2000;
    function stopInFlightPoll() {
        clearTimeout(_inFlightTimer);
        _inFlightTimer = null;
        _inFlightSid = null;
        _inFlightDelay = 2000;
    }
    function pollInFlight(sid, delayMs) {
        clearTimeout(_inFlightTimer);
        _inFlightTimer = null;
        if (!sid || document.hidden) return;
        _inFlightSid = String(sid);
        _inFlightTimer = setTimeout(function () {
            _inFlightTimer = null;
            if (document.hidden || String(sessionId) !== _inFlightSid) { _inFlightSid = null; return; }
            loadSession(_inFlightSid, { silent: true, preserveScroll: true, refsKnown: true }).catch(function () {});
        }, delayMs || 2000);
    }
    function loadSession(id, options) {
        var m = messages(), sameSession = String(sessionId) === String(id);
        var silent = !!(options && options.silent && sameSession);
        var scroll = options && options.preserveScroll && sameSession
            ? { top: m.scrollTop, atBottom: isNearBottom(m) } : null;
        if (!silent) {
            resetSession(null, { keepRunning: !!workspace });
        } else {
            ++_sessionSerial;
            if (_sessionAbort) _sessionAbort.abort();
            _sessionAbort = null;
        }
        var serial = _sessionSerial;
        var controller = _sessionAbort = new AbortController();
        var timeout = setTimeout(function () { controller.abort(); }, 15000);
        if (!silent) {
            setSessionLoading(true);
            messages().textContent = 'Loading conversation…';
        }
        return _fetch(API_BASE + '/sessions/' + encodeURIComponent(id), { signal: controller.signal, cache: 'no-store' })
            .then(function (r) {
                if (r.status === 401) throw AuthError();
                if (!r.ok) return r.json().catch(function () {
                    return {};
                }).then(function (j) {
                    var fallbackMsg = r.status === 404
                        ? 'This conversation is unavailable or no longer exists.'
                        : 'This conversation is unavailable with your current permissions.';
                    throw httpError(r.status, j && j.code === 'identity_changed' ? j : {
                        error: (j && j.error) || fallbackMsg
                    });
                });
                return r.json();
            })
            .then(function (s) {
                if (serial !== _sessionSerial || controller.signal.aborted) return;
                if (String(s.id) !== String(id) || (s.purpose && s.purpose !== purpose()) || (workspace && s.scope !== 'full') ||
                    (s.scope === 'report' && s.report !== _contextReport)) throw new Error('This conversation is unavailable in this context.');
                var sig = transcriptSignature(s);
                var unchanged = silent && sig === _lastTranscriptSig && messages().children.length > 0;
                if (scroll && s.interrupted_source_query_id) {
                    scroll = { top: m.scrollTop, atBottom: isNearBottom(m) };
                }
                _inFlightDelay = 2000;
                sessionId = s.id;
                sessionScope = s.scope;
                sessionReport = s.report;
                _lastTranscriptSig = sig;
                storeSession(sessionId, sessionScope, sessionReport);
                clearBgPending(String(s.id));
                if (!workspace) restoreWidgetDraft();
                if (workspace && !silent && !(options && options.refsKnown) && Array.isArray(s.context_refs)) { contextRefs = s.context_refs.filter(validRef).slice(0, 8); paintContext(); input().dispatchEvent(new Event('input')); }
                if (workspace && !silent) loadCaptures(s.id);
                if (!unchanged) {
                    hideThinking();
                    if (window.TrellumAssistantCharts) window.TrellumAssistantCharts.destroyIn(messages());
                    messages().innerHTML = '';
                    setAbout(s.alert_title);
                    if ((s.transcript || []).length) renderTranscript(s.transcript, s.interrupted_source_query_id);
                    else appendEmptyHint(s.alert_title ? 'This conversation starts from the alert above — ask about it.' : null);
                    renderPins();
                    syncReplyButtons();
                }
                setSessionLoading(false);
                var sourcePending = !s.in_flight && s.source_pending;
                var privatePending = !s.in_flight && s.private_run_pending;
                if (sourcePending) { clearIncompleteTurnNotices(); stopInFlightPoll(); waitForSource(sourcePending); pollSourceSoon(); }
                if (privatePending) { clearIncompleteTurnNotices(); stopInFlightPoll(); waitForSource(Object.assign({}, privatePending, { kind: 'private' })); pollSourceSoon(); }
                if (s.source_continuation) {
                    clearIncompleteTurnNotices(); stopInFlightPoll();
                    waitForSource(Object.assign({}, s.source_continuation, { continuing: true, reconcile: true }));
                    sourceStatus('Preparing your answer…'); pollSourceSoon();
                }
                if (s.private_continuation) {
                    clearIncompleteTurnNotices();
                    stopInFlightPoll();
                    waitForSource(Object.assign({}, s.private_continuation, { kind: 'private', continuing: true }));
                    _source.reconcile = true; sourceStatus('Preparing your answer…'); pollSourceSoon();
                }
                if (!sourcePending && !privatePending && !s.private_continuation && !s.source_continuation) {
                    var activeInFlight = !!(s.in_flight || _bgStreams.has(String(s.id)));
                    var bgErrorShown = false;
                    if (activeInFlight) {
                        setBusy(true);
                        showThinking();
                        pollInFlight(s.id);
                    } else if (_inFlightSid === String(s.id) || (silent && busy && !_abort)) {
                        stopInFlightPoll();
                        hideThinking();
                        setBusy(false);
                        if (workspaceUI) workspaceUI.onTurnEnd(s.id, {});
                    }
                    if (!silent && !activeInFlight && _bgErrors.has(String(s.id))) {
                        var pendingBg = _bgErrors.get(String(s.id));
                        _bgErrors.delete(String(s.id));
                        var bgErr = pendingBg && pendingBg.error;
                        if (bgErr) {
                            bgErrorShown = true;
                            if (workspace && (bgErr.status === 403 || bgErr.status === 404)) {
                                revokeVisible();
                                appendErrorBanner(bgErr.message);
                            } else {
                                var bgMsg = workspace && !bgErr.status && !bgErr.fromServer
                                    ? 'Reply outcome unconfirmed. Check conversation history before trying again.'
                                    : bgErr.message;
                                if (!input().value.trim() && pendingBg.draftMessage) {
                                    restoreQueuedOrigins(pendingBg.queuedRefs);
                                    input().value = pendingBg.draftMessage;
                                    input().dispatchEvent(new Event('input'));
                                }
                                appendErrorBanner(bgMsg);
                            }
                        }
                    }
                    var sysStatus = byId('assistantSystemStatus');
                    var hasErrorBanner = !!(sysStatus && !sysStatus.hidden && sysStatus.querySelector('.assistant-error-banner'));
                    if (!activeInFlight && s.source_continuation_error && !hasErrorBanner) {
                        appendErrorBanner(sourceContinuationError(s));
                        hasErrorBanner = true;
                    }
                    var incomplete = (!activeInFlight && !bgErrorShown && !hasErrorBanner)
                        ? s.continuation_interrupted ? { interrupted: true } : unansweredUserTurn(s.transcript || [])
                        : null;
                    if (incomplete) {
                        if (!unchanged || !messages().querySelector('.assistant-incomplete-turn')) appendIncompleteTurnNotice(incomplete);
                    } else {
                        clearIncompleteTurnNotices();
                    }
                }
                if (!unchanged) {
                    if (scroll && !scroll.atBottom) {
                        cancelScrollDown();
                        messages().scrollTop = scroll.top;
                    } else if (!_clarifyState) {
                        scrollDown(true);
                        revealInterruptedQuery(s.interrupted_source_query_id);
                    }
                }
                return s;
            }).catch(function (e) {
                if (serial !== _sessionSerial) return;
                if (silent && !(e.isAuth || e.status === 401 || e.status === 403 || e.status === 404 || e.code === 'identity_changed')) {
                    setSessionLoading(false);
                    if (busy && !_abort && !_source && String(sessionId) === String(id)) {
                        _inFlightDelay = Math.min(10000, Math.round(_inFlightDelay * 1.5));
                        pollInFlight(id, _inFlightDelay);
                    }
                    return;
                }
                if (window.TrellumAssistantCharts) window.TrellumAssistantCharts.destroyIn(messages());
                messages().innerHTML = '';
                appendErrorBanner(e.isAuth ? 'Your session has expired. Sign in to continue.' : e.name === 'AbortError' ? 'The conversation could not be loaded. Select it again to check its status.' : e.message);
                // A failed authoritative read cannot turn a send into a new chat.
                throw e;
            }).finally(function () {
                clearTimeout(timeout);
                if (_sessionAbort === controller) _sessionAbort = null;
            });
    }

    // The pinned line above a conversation opened from an alert email.
    function setAbout(title) {
        var a = byId('assistantAbout');
        a.textContent = title ? 'About alert: ' + title : '';
        a.hidden = !title;
    }

    function newSession() {
        forgetCreation();
        saveWidgetDraft(); storeSession(null);
        resetSession('New conversation started. What would you like to know?');
        contextRefs = []; paintContext(); input().value = ''; saveWidgetDraft();
    }

    function resetSession(intro, opts) {
        var keepRunning = !!(opts && opts.keepRunning);
        clearClarify();
        clearReplyTo();
        stopWorkTicker();
        stopInFlightPoll();
        _activeWork = null;
        _turnStartedAt = null;
        _stoppedSid = null;
        byId('assistantSystemStatus').replaceChildren(); byId('assistantSystemStatus').hidden = true;
        closeAnalysis(); invalidateContext();
        ++_sessionSerial;
        var detachCreation = keepRunning && _abort && creationPending && !creationPending.settled;
        if (detachCreation) creationPending.detachedTurn = _abort;
        else if (creationPending && creationPending.controller) { creationPending.controller.abort(); creationPending = null; }
        if (_decisionAbort) _decisionAbort.abort();
        _decisionAbort = null; decisionPending = false;
        if (_sessionAbort) _sessionAbort.abort();
        _sessionAbort = null;
        stop(false, keepRunning);
        clearSource();
        clearPrivateReads();
        clearCaptures();
        if (!keepRunning) abortAllBackgroundStreams();
        sessionId = null;
        sessionScope = null;
        sessionReport = null;
        _lastTranscriptSig = '';
        if (window.TrellumAssistantCharts) window.TrellumAssistantCharts.destroyIn(messages());
        messages().innerHTML = '';
        setAbout(null);
        appendEmptyHint(intro);
        renderPins();
        setSessionLoading(false);
    }

    // ── History popover ───────────────────────────────────────────────

    function relTime(v) {
        if (v == null) return '';
        var d = typeof v === 'number' ? new Date(v < 1e12 ? v * 1000 : v) : new Date(v);
        if (isNaN(d.getTime())) return '';
        var m = Math.round((Date.now() - d.getTime()) / 60000);
        if (m < 1) return 'just now';
        if (m < 60) return m + ' min ago';
        if (m < 60 * 24) return Math.round(m / 60) + ' h ago';
        if (m < 60 * 24 * 7) return Math.round(m / 1440) + ' d ago';
        return d.toLocaleDateString();
    }

    function historyPop() { return byId('assistantHistoryPop'); }

    function toggleHistory(force) {
        var pop = historyPop(), btn = byId('assistantHistory');
        var show = force != null ? force : pop.hidden;
        pop.hidden = !show;
        btn.setAttribute('aria-expanded', show ? 'true' : 'false');
        if (!show) return;
        pop.innerHTML = '<div class="assistant-hnote">Loading…</div>';
        _fetch(API_BASE + '/sessions?purpose=' + purpose() + (_contextReport ? '&report=' + encodeURIComponent(_contextReport) : ''))
            .then(function (r) { return r.ok ? r.json() : []; })
            .then(function (list) {
                list = Array.isArray(list) ? list : (list && list.sessions) || [];
                list = list.filter(function (s) {
                    return s.scope !== 'report' || s.report === _contextReport;
                });
                pop.innerHTML = '';
                if (!list.length) {
                    pop.appendChild(el('div', 'assistant-hnote', 'No conversations yet.'));
                    return;
                }
                list.forEach(function (sess) {
                    var row = el('div', 'assistant-hrow' + (sess.id === sessionId ? ' current' : ''));
                    var open = el('button', 'assistant-hopen');
                    open.type = 'button';
                    open.setAttribute('role', 'menuitem');
                    open.appendChild(el('span', 'assistant-htitle', sess.title || 'Untitled'));
                    open.appendChild(el('span', 'assistant-hmeta',
                        [relTime(sess.updated_at), sess.message_count != null ? sess.message_count + ' messages' : '']
                            .filter(Boolean).join(' · ')));
                    open.addEventListener('click', function () {
                        toggleHistory(false);
                        saveWidgetDraft(); loadSession(sess.id).catch(function () {});
                    });
                    var del = el('button', 'assistant-hdel', '✕');
                    del.type = 'button';
                    del.setAttribute('aria-label', 'Delete conversation');
                    del.addEventListener('click', function () {
                        if (!window.confirm('Delete this conversation?')) return;
                        _fetch(API_BASE + '/sessions/' + encodeURIComponent(sess.id), { method: 'DELETE' })
                            .then(function (response) {
                                if (response.ok) {
                                    row.remove();
                                    if (sess.id === sessionId) newSession();
                                    return;
                                }
                                return response.json().then(function (body) {
                                    throw new Error(body.code === 'kept_work' ? body.error :
                                        'Deletion could not be confirmed. Your conversation is still shown.');
                                });
                            })
                            .catch(function (error) {
                                var note = pop.querySelector('[data-delete-error]');
                                if (!note) {
                                    note = el('div', 'assistant-hnote');
                                    note.dataset.deleteError = 'true';
                                    note.setAttribute('role', 'status');
                                    pop.appendChild(note);
                                }
                                note.textContent = error.message || 'Deletion could not be confirmed.';
                            });
                    });
                    row.appendChild(open);
                    row.appendChild(del);
                    pop.appendChild(row);
                });
            })
            .catch(function () {
                pop.innerHTML = '<div class="assistant-hnote">Could not load history.</div>';
            });
    }

    // ── Per-answer actions: copy, pin ─────────────────────────────────

    function turnIndex(msgEl) {
        return Array.prototype.indexOf.call(messages().querySelectorAll('.assistant-msg.assistant'), msgEl);
    }

    // Markdown → clipboard text: tables become TSV, everything else is the
    // source as written.
    function copyText(md) {
        return md.split('\n').map(function (line) {
            if (!/^\s*\|/.test(line)) return line;
            var cells = line.replace(/^\s*\||\|\s*$/g, '').split('|').map(function (c) { return c.trim(); });
            if (cells.every(function (c) { return /^:?-{2,}:?$/.test(c); })) return null;
            return cells.join('\t');
        }).filter(function (l) { return l !== null; }).join('\n');
    }

    function pinsStorageKey() {
        var base = LS_PINS + ':' + purposeKey();
        return workspace ? base + ':' + (workspace.dataset.assistantUser || '') : base;
    }
    function pinSet() {
        var all = lsJson(pinsStorageKey());
        return sessionId && Array.isArray(all[sessionId]) ? all[sessionId] : [];
    }
    function savePins(list) {
        if (!sessionId) return;
        var key = pinsStorageKey();
        var all = lsJson(key);
        if (list.length) {
            delete all[sessionId];
            all[sessionId] = list;
        } else delete all[sessionId];
        var keys = Object.keys(all);
        while (keys.length > 50) delete all[keys.shift()];
        lsSet(key, JSON.stringify(all));
    }

    // Pinned answers are copies (minus their own controls) in a collapsible
    // strip above the message list. ponytail: pins live in localStorage,
    // per browser; move them into session metadata if they need to follow
    // the person across devices.
    function renderPins() {
        var strip = byId('assistantPinned'), body = strip.querySelector('.assistant-pinned-body');
        var pins = pinSet(), all = messages().querySelectorAll('.assistant-msg.assistant');
        body.innerHTML = '';
        pins.forEach(function (t) {
            var src = all[t];
            if (!src) return;
            var copy = src.cloneNode(true);
            copy.querySelectorAll('.assistant-actions, .assistant-prov').forEach(function (n) { n.remove(); });
            copy.querySelectorAll('.assistant-inline-chart').forEach(function (card) {
                var heading = card.querySelector('.assistant-inline-chart-title');
                card.replaceWith(el('p', 'assistant-inline-chart-pin', '[Chart: ' + (heading ? heading.textContent : 'Visual chart') + ']'));
            });
            copy.classList.add('pinned');
            body.appendChild(copy);
        });
        strip.hidden = !body.childNodes.length;
        all.forEach(function (m, i) {
            var b = m.querySelector('.assistant-pin');
            if (b) b.setAttribute('aria-pressed', pins.indexOf(i) >= 0 ? 'true' : 'false');
        });
    }

    var ICON_COPY = '<svg class="assistant-act-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M10.5 5.5V3.5A1.5 1.5 0 0 0 9 2H3.5A1.5 1.5 0 0 0 2 3.5V9a1.5 1.5 0 0 0 1.5 1.5h2"/></svg>';
    var ICON_CHECK = '<svg class="assistant-act-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 4.5"/></svg>';
    var ICON_PIN = '<svg class="assistant-act-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9.8 2.4 13.6 6.2 12 7.8l-1.5-.3-2.6 2.6.4 1.8-1.2 1.2-2.2-2.2-2.5 2.5-.4-.4 2.5-2.5L2.3 8.3 3.5 7.1l1.8.4 2.6-2.6-.3-1.5 2.2-1Z"/></svg>';
    var ICON_REPLY = '<svg class="assistant-act-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6.5 4 2.5 8l4 4"/><path d="M3 8h6.5a4 4 0 0 1 4 4v.5"/></svg>';
    var ICON_REPORT = '<svg class="assistant-output-svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2" width="11" height="12" rx="2"/><path d="M5.5 10.5V8"/><path d="M8 10.5V5.5"/><path d="M10.5 10.5V7"/></svg>';
    var ICON_ANALYSIS = '<svg class="assistant-output-svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2.5" width="12" height="11" rx="2"/><path d="M2 6h12"/><path d="M6.5 6v7.5"/></svg>';
    var ICON_OPEN = '<svg class="assistant-output-arrow" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.5h6.5V10"/><path d="M12.5 3.5 5 11"/></svg>';

    var _clarifyState = null;

    function clearClarify() {
        _clarifyState = null;
        var dock = byId('assistantClarify');
        if (contextTrigger && dock && dock.contains(contextTrigger)) invalidateContext();
        if (dock) { dock.replaceChildren(); dock.hidden = true; }
        if (input()) input().removeAttribute('aria-describedby');
    }

    function dismissClarification() {
        var st = _clarifyState;
        if (st && !input().value) {
            var typed = st.answers.find(function (answer) { return answer.custom.trim(); });
            if (typed) input().value = typed.custom;
        }
        clearClarify();
        input().dispatchEvent(new Event('input'));
        input().focus({ preventScroll: true });
    }

    function fallbackClarifyQuestions(text) {
        if (typeof text !== 'string' || text.indexOf(_CLARIFY_PREFIX) !== 0) return [];
        var body = text.slice(_CLARIFY_PREFIX.length).trim();
        if (!body) return [];
        var parts = body.split(/\n{2,}/).map(function (p) { return p.trim(); }).filter(Boolean);
        var prompt = parts.find(function (p) { return p.indexOf('?') >= 0; }) || parts[0];
        return [{ id: 'clarification', header: 'Your answer', question: prompt.slice(0, 240), options: [] }];
    }

    function clarificationAnswer(question, answer) {
        if (answer.choice !== null) return question.options[answer.choice].label;
        return answer.custom.trim();
    }

    function captureClarificationDraft() {
        var st = _clarifyState;
        if (!st || st.needsReport) return;
        var answer = st.answers[st.step];
        if (answer.custom === input().value) return;
        answer.custom = input().value;
        answer.choice = null;
        byId('assistantClarify').querySelectorAll('[aria-checked="true"]').forEach(function (row) {
            row.classList.remove('is-selected');
            row.setAttribute('aria-checked', 'false');
        });
    }

    function goToClarificationStep(step) {
        var st = _clarifyState;
        st.step = step;
        input().value = st.answers[step].custom;
        input().dispatchEvent(new Event('input'));
        renderClarify();
        input().focus({ preventScroll: true });
    }

    function sendClarification(fromEnter) {
        var st = _clarifyState;
        captureClarificationDraft();
        if (fromEnter && st.step < st.questions.length - 1) {
            goToClarificationStep(st.step + 1);
            return;
        }
        var lines = st.questions.flatMap(function (question, index) {
            var value = clarificationAnswer(question, st.answers[index]);
            if (!value) return [];
            return [st.questions.length > 1 && question.header ? question.header + ': ' + value : value];
        });
        if (!lines.length) return;
        return sendDraft(false, { text: lines.join('\n'), state: st, snapshot: JSON.stringify(st) });
    }

    function renderClarify() {
        var dock = byId('assistantClarify'), st = _clarifyState;
        var qs = st.questions;
        dock.replaceChildren();
        dock.hidden = false;
        if (!dock.dataset.clarifyKeyBound) {
            dock.dataset.clarifyKeyBound = '1';
            dock.addEventListener('keydown', function (e) {
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    dismissClarification();
                }
            });
        }

        var head = el('div', 'assistant-clarify-head');
        var titleWrap = el('div', 'assistant-clarify-title');
        titleWrap.appendChild(el('span', 'assistant-clarify-dot', ''));
        titleWrap.appendChild(el('span', '', !st.needsReport && qs.length > 1 ? 'Clarification · ' + (st.step + 1) + ' of ' + qs.length : 'Clarification needed'));
        head.appendChild(titleWrap);
        var dismiss = el('button', 'assistant-clarify-close', '✕');
        dismiss.type = 'button';
        dismiss.setAttribute('aria-label', 'Dismiss clarification prompt');
        dismiss.title = 'Dismiss and type in chat';
        dismiss.addEventListener('click', function () { dismissClarification(); });
        head.appendChild(dismiss);
        dock.appendChild(head);

        if (st.needsReport) {
            var choose = el('button', 'assistant-clarify-nav', 'Choose a report');
            choose.type = 'button';
            choose.setAttribute('aria-expanded', 'false');
            choose.setAttribute('aria-controls', 'assistantContextPicker');
            choose.addEventListener('click', function () {
                openContextPicker(choose, function (ref) {
                    if (busy || sessionLoading || !available || _clarifyState !== st) return;
                    // The explicit choice replaces earlier report attachments for this question.
                    var previous = contextRefs;
                    contextRefs = contextRefs.filter(function (item) { return item.kind !== 'report'; });
                    if (!addContext(ref)) { contextRefs = previous; return; }
                    invalidateContext();
                    if (!qs.length) {
                        sendText('Use the selected report.');
                        input().focus({ preventScroll: true });
                        return;
                    }
                    st.needsReport = false;
                    st.answers[0].custom = input().value;
                    goToClarificationStep(0);
                });
            });
            dock.appendChild(choose);
            return;
        }

        var q = qs[st.step], ans = st.answers[st.step];
        if (qs.length > 1) {
            var tabs = el('div', 'assistant-clarify-steps');
            qs.forEach(function (item, idx) {
                var a = st.answers[idx] || {};
                var filled = !!clarificationAnswer(item, a);
                var tab = el('button', 'assistant-clarify-step' + (idx === st.step ? ' is-current' : '') + (filled ? ' is-done' : ''), (idx + 1) + '. ' + (item.header || 'Question ' + (idx + 1)));
                tab.type = 'button';
                if (idx === st.step) tab.setAttribute('aria-current', 'step');
                tab.addEventListener('click', function () { goToClarificationStep(idx); });
                tabs.appendChild(tab);
            });
            dock.appendChild(tabs);
        }

        var question = el('div', 'assistant-clarify-q');
        question.id = 'assistantClarifyQuestion';
        question.innerHTML = renderMarkdown(q.question);
        dock.appendChild(question);
        input().setAttribute('aria-describedby', question.id);

        var optsWrap = el('div', 'assistant-clarify-options');
        var letters = ['A', 'B', 'C', 'D'];
        var opts = Array.isArray(q.options) ? q.options.slice(0, 4) : [];
        if (opts.length) {
            optsWrap.setAttribute('role', 'radiogroup');
            optsWrap.setAttribute('aria-label', q.question || 'Clarification options');
        }
        if (opts.length) {
            opts.forEach(function (opt, idx) {
                var row = el('button', 'assistant-clarify-opt' + (ans.choice === idx ? ' is-selected' : ''));
                row.type = 'button';
                row.setAttribute('role', 'radio');
                row.setAttribute('aria-checked', String(ans.choice === idx));
                var key = el('span', 'assistant-clarify-key', letters[idx]);
                var copy = el('span', 'assistant-clarify-opt-text');
                copy.appendChild(el('strong', '', opt.label));
                if (opt.description) copy.appendChild(el('span', 'assistant-clarify-opt-desc', opt.description));
                row.append(key, copy);
                row.addEventListener('click', function () {
                    st.answers[st.step] = { choice: idx, custom: '' };
                    goToClarificationStep(Math.min(st.step + 1, qs.length - 1));
                });
                row.addEventListener('keydown', function (e) {
                    if (e.key !== 'ArrowDown' && e.key !== 'ArrowRight' && e.key !== 'ArrowUp' && e.key !== 'ArrowLeft') return;
                    var buttons = Array.from(optsWrap.querySelectorAll('.assistant-clarify-opt'));
                    if (!buttons.length) return;
                    e.preventDefault();
                    var at = buttons.indexOf(row);
                    var step = (e.key === 'ArrowDown' || e.key === 'ArrowRight') ? 1 : -1;
                    buttons[(at + step + buttons.length) % buttons.length].focus();
                });
                optsWrap.appendChild(row);
            });
        }

        if (opts.length) dock.appendChild(optsWrap);

        if (qs.length > 1) {
            var foot = el('div', 'assistant-clarify-foot');
            if (st.step > 0) {
                var back = el('button', 'assistant-clarify-nav', 'Back');
                back.type = 'button';
                back.addEventListener('click', function () { goToClarificationStep(st.step - 1); });
                foot.appendChild(back);
            }
            if (st.step < qs.length - 1) {
                var next = el('button', 'assistant-clarify-nav', 'Next');
                next.type = 'button';
                next.addEventListener('click', function () { goToClarificationStep(st.step + 1); });
                foot.appendChild(next);
            }
            if (foot.children.length) dock.appendChild(foot);
        }
        function alignQuestion() {
            var box = messages(), last = lastAnswer();
            if (box && last) {
                if (last.offsetHeight > box.clientHeight - 24) {
                    cancelScrollDown();
                    var delta = last.getBoundingClientRect().top - box.getBoundingClientRect().top - 12;
                    box.scrollTop = Math.max(0, box.scrollTop + delta);
                } else {
                    scrollDown(true);
                }
            } else {
                scrollDown(true);
            }
        }
        alignQuestion();
        window.requestAnimationFrame(alignQuestion);
    }

    function showClarify(clarify, fallbackText) {
        var needsReport = clarify && Array.isArray(clarify.fields) && clarify.fields.indexOf('report') >= 0;
        var qs = clarify && Array.isArray(clarify.questions) && clarify.questions.length
            ? clarify.questions.slice(0, 4)
            : needsReport ? [] : fallbackClarifyQuestions(fallbackText);
        if (!needsReport && !qs.length) { clearClarify(); return; }
        clearClarify();
        var shape = JSON.stringify([needsReport, qs]), identity = 2166136261;
        // Match saved answers to the authorized prompt without storing its text.
        for (var i = 0; i < shape.length; i++) identity = Math.imul(identity ^ shape.charCodeAt(i), 16777619);
        _clarifyState = { identity: identity, questions: qs, step: 0, needsReport: needsReport, answers: qs.map(function (_, index) {
            return { choice: null, custom: index === 0 ? input().value : '' };
        }) };
        renderClarify();
    }

    function clarificationDraft() {
        var st = _clarifyState;
        if (!st) return null;
        return { identity: st.identity, needsReport: st.needsReport, step: st.step, answers: st.answers.map(function (answer) {
            return { choice: answer.choice, custom: answer.custom.slice(0, 16000) };
        }) };
    }

    function restoreClarification(saved) {
        var st = _clarifyState;
        if (!st || !saved || st.identity !== saved.identity || !Array.isArray(saved.answers) || !st.questions.length) return;
        if (!saved.needsReport && contextRefs.some(function (ref) { return ref.kind === 'report'; })) st.needsReport = false;
        if (st.needsReport) return;
        st.step = Number.isInteger(saved.step) && saved.step >= 0 && saved.step < st.questions.length ? saved.step : 0;
        st.answers = st.questions.map(function (question, index) {
            var answer = saved.answers[index] || {}, options = question.options || [];
            var choice = Number.isInteger(answer.choice) && answer.choice >= 0 && answer.choice < Math.min(4, options.length) ? answer.choice : null;
            return { choice: choice, custom: typeof answer.custom === 'string' ? answer.custom.slice(0, 16000) : '' };
        });
        input().value = st.answers[st.step].custom;
        autosize();
        renderClarify();
    }

    function decorate(msgEl, md) {
        if (!msgEl || msgEl.querySelector('.assistant-actions')) return;
        msgEl.dataset.md = assistantPresentationText(md);
        var bar = el('div', 'assistant-actions');
        function btn(cls, label, iconSvg) {
            var b = el('button', cls);
            b.type = 'button';
            b.setAttribute('aria-label', label);
            b.title = label;
            b.innerHTML = iconSvg;
            bar.appendChild(b);
            return b;
        }
        btn('assistant-copy', 'Copy answer', ICON_COPY).addEventListener('click', function () {
            var self = this;
            var text = copyText(msgEl.dataset.md || '');
            var done = function () {
                self.innerHTML = ICON_CHECK;
                self.classList.add('is-copied');
                self.title = 'Copied';
                setTimeout(function () {
                    self.innerHTML = ICON_COPY;
                    self.classList.remove('is-copied');
                    self.title = 'Copy answer';
                }, 1400);
            };
            if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, function () {});
        });
        btn('assistant-pin', 'Pin answer', ICON_PIN).addEventListener('click', function () {
            var t = turnIndex(msgEl), pins = pinSet(), at = pins.indexOf(t);
            if (at >= 0) pins.splice(at, 1); else pins.push(t);
            savePins(pins.sort(function (a, b) { return a - b; }));
            renderPins();
        });
        var replyBtn = btn('assistant-reply', 'Reply to this response', ICON_REPLY);
        replyBtn.setAttribute('aria-pressed', 'false');
        replyBtn.addEventListener('click', function () {
            var idx = turnIndex(msgEl);
            if (_replyTo && _replyTo.index === idx) clearReplyTo();
            else setReplyTo(idx, msgEl.dataset.md || '');
        });
        if (workspace && (canAuthorWorkspace || repositoryBlocked()) && msgEl.querySelector('table')) {
            btn('assistant-draft-report', 'Draft report from this answer', 'Draft report').addEventListener('click', function (event) {
                if (workspace.classList.contains('has-private-report') || !allowRepositoryAction('draft', event.currentTarget) || !canDraftReport) return;
                draftFromAnswer(msgEl, 'Build a new private report from the answer I replied to. ' +
                    'Use the same data, period, filters and units. Include key metrics, a labeled chart ' +
                    'and a supporting table. Identify missing data. Build the preview and keep it private.');
            });
        }
        msgEl.appendChild(bar);
    }

    function renderTranscript(transcript, interruptedQueryId) {
        if (!transcript.length) return;
        closeAssistant();
        clearPrivateReads();
        stopWorkTicker();
        _activeWork = null;
        if (window.TrellumAssistantCharts) window.TrellumAssistantCharts.destroyIn(messages());
        messages().innerHTML = '';
        // Provenance from a turn's tool entries lands under that turn's last
        // answer, i.e. it is flushed when the next question starts.
        var pending = [], answer = null, turnStartTs = null, turnEndTs = null;
        function finalizeWork() {
            if (_activeWork) {
                var dur = (turnStartTs != null && turnEndTs != null && turnEndTs >= turnStartTs)
                    ? (turnEndTs - turnStartTs) : null;
                finishTurnWork(dur);
            }
        }
        function flush() { finalizeWork(); renderProvenance(answer, pending); pending = []; answer = null; turnStartTs = null; turnEndTs = null; }
        var resultEntries = transcript.filter(function (entry) { return entry.private_result; }).slice(-4);
        var lastVisibleEntry = null;
        transcript.forEach(function (entry) {
            if (entry.role === 'user' && typeof entry.content === 'string') {
                flush();
                appendUser(entry.content, entry.reply_to || null, { historical: true });
                turnStartTs = typeof entry.ts === 'number' ? entry.ts : null;
                lastVisibleEntry = entry;
            } else if (entry.role === 'assistant') {
                var blocks = Array.isArray(entry.content)
                    ? entry.content
                    : [{ type: 'text', text: String(entry.content || '') }];
                var lastTextIdx = -1;
                for (var bi = 0; bi < blocks.length; bi++) {
                    if (blocks[bi].type === 'text' && blocks[bi].text) lastTextIdx = bi;
                }
                blocks.forEach(function (b, bi) {
                    if (b.type === 'text' && b.text) {
                        if (typeof entry.ts === 'number') turnEndTs = entry.ts;
                        finalizeWork();
                        answer = appendAssistant(b.text, bi === lastTextIdx ? entry.charts : null);
                        lastVisibleEntry = entry;
                    }
                });
            } else if (entry.private_result) {
                if (typeof entry.ts === 'number') turnEndTs = entry.ts;
                finalizeWork();
                renderPrivateResult(entry.private_result, false, resultEntries.indexOf(entry) >= 0);
            } else if (entry.role === 'tool' && entry.proposal) {
                if (typeof entry.ts === 'number') turnEndTs = entry.ts;
                finalizeWork();
                appendProposal(entry.proposal);
            } else if (entry.role === 'tool' && entry.source_access_card) {
                if (typeof entry.ts === 'number') turnEndTs = entry.ts;
                finalizeWork();
                appendSourceAccessCard(entry.source_access_card);
            } else if (entry.role === 'tool') {
                if (typeof entry.ts === 'number') turnEndTs = entry.ts;
                if (entry.provenance) {
                    pending.push(entry.provenance);
                    if (entry.provenance.kind === 'source_query') {
                        renderSourceEvidence(entry.provenance, {
                            historical: true,
                            expanded: entry.provenance.query_id === interruptedQueryId
                        });
                    }
                } else if (entry.name && !entry._internal && String(entry.result || '').indexOf('Deferred:') !== 0) {
                    appendTool(entry.name, entry.tool_use_id, { historical: true, done: true, isError: !!entry.is_error });
                }
            }
        });
        flush();
        if (lastVisibleEntry && lastVisibleEntry.role === 'assistant') {
            var lastText = Array.isArray(lastVisibleEntry.content)
                ? (lastVisibleEntry.content.find(function (b) { return b.type === 'text' && b.text; }) || {}).text || ''
                : String(lastVisibleEntry.content || '');
            if (lastVisibleEntry.clarification || lastText.indexOf(_CLARIFY_PREFIX) === 0) {
                showClarify(lastVisibleEntry.clarification, lastText);
            } else {
                clearClarify();
            }
        } else {
            clearClarify();
        }
        scrollDown();
    }

    function handleEvent(ev) {
        switch (ev.type) {
            case 'private_run_wait':
                waitForSource(Object.assign({}, ev, { kind: 'private' }));
                break;
            case 'private_result':
                renderPrivateResult(ev, true);
                break;
            case 'source_wait':
                waitForSource(ev);
                break;
            case 'source_evidence':
                renderSourceEvidence(ev.evidence);
                break;
            case 'turn_start':
                showWorkspaceRuntime(ev.workspace_runtime);
                showThinking();
                break;
            case 'text_delta':
                hideThinking();
                hideActivity();
                if (_activeWork && _activeWork.classList.contains('is-working')) finishTurnWork();
                _gotText = true;
                appendAssistantDelta(ev.text);
                break;
            case 'done':
                hideActivity();
                var doneText = _liveMd;
                var doneTarget = _live || lastAnswer();
                renderProvenance(doneTarget, _prov);
                _prov = [];
                finishTurnWork();
                closeAssistant();
                if (Array.isArray(ev.charts) && ev.charts.length && doneTarget) {
                    mountCharts(doneTarget, ev.charts, { live: true });
                }
                renderPins();
                if (ev.clarification || (doneText && doneText.indexOf(_CLARIFY_PREFIX) === 0)) {
                    showClarify(ev.clarification, doneText);
                } else if (!_gotText) {
                    var sysStatus = byId('assistantSystemStatus');
                    var hasErr = !!(sysStatus && !sysStatus.hidden && sysStatus.querySelector('.assistant-error-banner'));
                    var nodes = messages().querySelectorAll('.assistant-msg.user, .assistant-msg.assistant');
                    var lastNode = nodes[nodes.length - 1];
                    if (!hasErr && lastNode && lastNode.classList.contains('user')) {
                        var hasTurnWork = false, sib = lastNode.nextElementSibling;
                        while (sib) {
                            if (sib.hasAttribute('data-private-result')) { hasTurnWork = true; break; }
                            sib = sib.nextElementSibling;
                        }
                        appendIncompleteTurnNotice({ hasWork: hasTurnWork });
                    }
                }
                break;
            case 'tool_use':
                hideThinking();
                closeAssistant();
                appendTool(ev.name, ev.id);
                showThinking();
                break;
            case 'tool_result':
                if (ev.provenance) {
                    if (ev.provenance.kind === 'source_query') renderSourceEvidence(ev.provenance, { historical: false });
                    else _prov.push(ev.provenance);
                }
                var chip = toolChip(ev);
                if (chip) {
                    chip.classList.add(ev.is_error ? 'error' : 'done');
                    chip.lastChild.textContent = (_toolLabels[ev.name] || ev.name) + (ev.is_error ? ' hit a problem' : '');
                }
                if (_activeWork) updateWorkSummary(_activeWork, true);
                break;
            case 'proposal':
                closeAssistant();
                appendProposal(ev);
                break;
            case 'source_access_card':
                closeAssistant();
                appendSourceAccessCard(ev);
                break;
            case 'rate_limit':
                showThinking();
                break;
            case 'error':
                if (_live && _live.isConnected) {
                    if (_liveRaf && typeof window.cancelAnimationFrame === 'function') {
                        window.cancelAnimationFrame(_liveRaf);
                        _liveRaf = 0;
                    }
                    _live.remove();
                    _live = null;
                    _liveMd = '';
                }
                // Surfaces through send()'s catch as a failed turn (Retry).
                var err = new Error(errorText(ev.code, ev.message));
                if (ev.code === 'access_changed') { err.status = 403; }
                err.code = ev.code;
                err.detail = ev.detail;
                err.fromServer = true;
                throw err;
        }
    }

    function parseFrames(buffer, onEvent) {
        var idx;
        while ((idx = buffer.indexOf('\n\n')) >= 0) {
            var frame = buffer.slice(0, idx);
            buffer = buffer.slice(idx + 2);
            // Lines starting with ":" are SSE comments (the server's keepalives).
            var data = frame.split('\n').filter(function (l) { return l.charAt(0) !== ':'; })
                .map(function (l) { return /^data: /.test(l) ? l.slice(6) : null; })
                .filter(function (l) { return l !== null; })
                .join('\n');
            if (!data) continue;
            var ev = null;
            try { ev = JSON.parse(data); } catch (e) { /* skip bad frame */ }
            if (ev) onEvent(ev);
        }
        return buffer;
    }

    // While a reply streams, Send is Stop: it aborts the fetch, which ends
    // the read loop with an AbortError that the catch below treats as "the
    // person changed their mind", not a failure. Switching chats in workspace
    // detaches the stream into _bgStreams so the server finishes cleanly.
    var _abort = null, _reader = null, _gotText = false, _cancelPromise = null, _stoppedSid = null;
    var _bgStreams = new Map(), _bgErrors = new Map(), _bgPending = new Map();
    function clearBgPending(sid) {
        var key = sid ? String(sid) : '';
        if (!key) return;
        var entry = _bgPending.get(key);
        if (!entry) return;
        entry.cancelled = true;
        clearTimeout(entry.timer); entry.timer = null;
        if (entry.abort) entry.abort.abort();
        entry.abort = null;
        _bgPending.delete(key);
    }
    function abortAllBackgroundStreams() {
        Array.from(_bgPending.keys()).forEach(clearBgPending);
        _bgStreams.forEach(function (bg) {
            if (bg.reader) bg.reader.cancel().catch(function () {});
            if (bg.abort) bg.abort.abort();
        });
        _bgStreams.clear();
        _bgErrors.clear();
    }

    function setBusy(on) {
        var act = byId('assistantActivity');
        var stick = !!(on && act && act.hidden && isNearBottom());
        busy = on;
        if (act) {
            if (on) {
                act.hidden = false;
                if (!act.textContent) act.textContent = 'Waiting for a reply…';
            } else if (!_source && !(_sourceProgress && _sourceProgress.isConnected)) {
                act.hidden = true;
                act.textContent = '';
            }
        }
        if (stick) scrollDown(true);
        var b = byId('assistantSend');
        // Hosted report frames may unload before their assistant mounts.
        if (!b) return;
        b.disabled = sessionLoading || !!activeReportSend || (!available && !on);
        b.textContent = on ? 'Stop' : 'Send';
        b.setAttribute('aria-label', on ? 'Stop the reply' : 'Send');
        b.classList.toggle('assistant-stop', on);
        // A decision edits the transcript a streaming turn is about to save.
        messages().querySelectorAll('.assistant-proposal:not(.settled) button').forEach(function (x) {
            x.disabled = on;
        });
    }

    function cancelServerTurn(sid) {
        if (!sid) return Promise.resolve();
        var controller = new AbortController();
        var timer = setTimeout(function () { controller.abort(); }, 3000);
        return _fetch(API_BASE + '/sessions/' + sid + '/message', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            signal: controller.signal,
            body: JSON.stringify({ cancel_turn: true, purpose: purpose() })
        }).catch(function () {}).finally(function () { clearTimeout(timer); });
    }

    function stop(notifyServer, detach) {
        var activeSid = sessionId ? String(sessionId) : null;
        var bg = activeSid ? _bgStreams.get(activeSid) : null;
        var wasStreaming = (busy && (!_source || _sourceResuming)) || !!bg;
        ++_turnSerial;
        stopInFlightPoll();
        if (notifyServer) {
            ++_sessionSerial;
            if (_sessionAbort) { _sessionAbort.abort(); _sessionAbort = null; }
            clearBgPending(activeSid);
        }
        if (detach && !notifyServer && !activeSid && _abort && creationPending && creationPending.detachedTurn === _abort) {
            _abort._detachedFromCreation = true;
            _abort = null; _reader = null;
            finishTurnWork(); hideThinking(); closeAssistant(); setBusy(false);
            return;
        }
        if (detach && !notifyServer && activeSid) {
            if (_abort) {
                sessionId = null;
                _bgStreams.set(activeSid, { sid: activeSid, abort: _abort, reader: _reader });
                _reader = null; _abort = null;
                if (_sourceResuming) { _sourceResuming = false; clearSource(); }
                finishTurnWork();
                hideThinking(); closeAssistant(); setBusy(false);
                if (workspaceUI && workspaceUI.onTurnStart) workspaceUI.onTurnStart(activeSid);
                return;
            }
            if (_source) {
                var handoff = _source;
                sessionId = null;
                clearSource();
                finishTurnWork(); hideThinking(); closeAssistant();
                startBgPending(activeSid, handoff);
                return;
            }
        }
        // Cancel the body reader too: it ends the read loop even when the
        // response body is not wired to the signal (proxies, stubs).
        if (_reader) _reader.cancel().catch(function () {});
        if (_abort) _abort.abort();
        _reader = null; _abort = null;
        if (bg) {
            _bgStreams.delete(activeSid);
            if (bg.reader) bg.reader.cancel().catch(function () {});
            if (bg.abort) bg.abort.abort();
        }
        if (!_source) finishTurnWork();
        hideThinking(); closeAssistant(); setBusy(!!_source);
        if (notifyServer && wasStreaming && activeSid) {
            _stoppedSid = activeSid;
            if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(activeSid, { cancelled: true, deferRefresh: true });
            var p = cancelServerTurn(activeSid);
            _cancelPromise = p;
            p.finally(function () {
                if (_cancelPromise === p) _cancelPromise = null;
                if (workspaceUI && workspaceUI.refresh) workspaceUI.refresh();
            });
        }
    }

    function send(fromEnter) {
        // The second click of Send must not become Stop after the first starts work.
        if (fromEnter && fromEnter.detail > 1) return;
        if (sessionLoading || decisionPending) return;
        if (_source) {
            cancelSource();
            return;
        }
        if (busy) {
            stop(true);
            setBusy(false);
            return;
        }
        sendDraft(fromEnter === true);
    }

    function restoreQueuedOrigins(refs) {
        if (!refs || !refs.length) return;
        contextRefs = contextRefs.map(function (ref) {
            return refs.find(function (item) {
                return item.kind === ref.kind && item.id === ref.id && item.revision === ref.revision;
            }) || ref;
        });
        paintContext();
    }

    function clearSentDraft(queued) {
        if (queued) {
            contextRefs = contextRefs.map(function (item) {
                if (!item.queuedOrigin) return item;
                var plain = Object.assign({}, item);
                delete plain.queuedOrigin;
                return plain;
            });
        }
        input().value = '';
        input().dispatchEvent(new Event('input'));
        autosize();
    }

    function sendDraft(fromEnter, clarification) {
        if (sessionLoading || decisionPending || busy || _source || activeReportSend || !available) return false;
        if (_clarifyState && !_clarifyState.needsReport && !clarification) return sendClarification(fromEnter === true);
        var draftText = input().value.trim();
        var text = clarification ? clarification.text : draftText;
        if (!text) return false;
        var queuedRefs = contextRefs.filter(function (ref) { return ref.queuedOrigin; });
        var queued = queuedRefs.length > 0;
        var report = !queued && workspaceUI && workspaceUI.reportContext();
        function submit(ref) {
            if (clarification) clearClarify();
            clearSentDraft(queued);
            sendText(text, { useReply: !clarification, activeReport: ref, queuedRefs: queuedRefs });
        }
        if (!report) { submit(); return true; }
        if (!report.revision) {
            appendErrorBanner('Open the current report version before sending. Your draft is still here.');
            return false;
        }
        var sid = sessionId, refs = JSON.stringify(contextRefs);
        activeReportSend = workReference(report.work, report.revision, report.label, null, report.current,
            { attach: false, report: true }).then(function (ref) {
            if (!report.current() || sid !== sessionId || decisionPending || busy || _source || sessionLoading || !available ||
                input().value.trim() !== draftText || JSON.stringify(contextRefs) !== refs ||
                (clarification && (_clarifyState !== clarification.state || JSON.stringify(_clarifyState) !== clarification.snapshot))) return;
            // The authorized open report supersedes plain chips for the same work.
            var nextRefs = contextRefs.map(function (item) {
                if (item.kind !== ref.kind || item.id !== ref.id || item.chart || item.queuedOrigin ||
                    item.revision === ref.revision) return item;
                return Object.assign({}, item, { revision: ref.revision });
            });
            if (nextRefs.length >= 8 && !nextRefs.some(function (item) {
                return item.kind === ref.kind && item.id === ref.id && item.revision === ref.revision;
            })) {
                appendErrorBanner('Remove one attachment to include the open report in this message.');
                return;
            }
            contextRefs = nextRefs;
            submit(ref);
        }).catch(function (e) {
            if (report.current() && sid === sessionId) {
                appendErrorBanner(e.name === 'AbortError' ? 'The report context lookup was interrupted. Your draft is still here.' : e.message);
            }
        }).finally(function () {
            activeReportSend = null;
            byId('assistantSend').disabled = sessionLoading || (!available && !busy && !_source);
        });
        byId('assistantSend').disabled = true;
        return true;
    }

    // One turn: the composer's text, or the automatic follow-up a decided
    // proposal posts so the model hears what happened.
    var _turnSerial = 0, _turnStartedAt = null;
    function sendText(text, opts) {
        if (busy || _source || sessionLoading || !available) return;
        var activeReply = (opts && opts.useReply && _replyTo) ? Object.assign({}, _replyTo) : null;
        if (activeReply) clearReplyTo();
        var page = { path: contextPath(), title: (_hostedDocument && _hostedDocument.title) || document.title || '' };
        var activeReport = opts && opts.activeReport;
        var referenceChart = contextRefs.find(function (ref) { return ref.chart; });
        if (referenceChart) page.chart = referenceChart.chart;
        else if (_chart) { page.chart = _chart; _chart = null; }
        var turnRefs = activeReport ? contextRefs.filter(function (ref) {
            return ref.kind !== activeReport.kind || ref.id !== activeReport.id || ref.revision !== activeReport.revision;
        }) : contextRefs;
        var turnBody = { message: text, page: page, purpose: purpose(), context_refs: turnRefs.map(wireRef) };
        if (activeReport) turnBody.active_report = wireRef(activeReport);
        if (activeReply) {
            turnBody.reply_to = { index: activeReply.index };
            if (typeof activeReply.chartIndex === 'number') turnBody.reply_to.chart_index = activeReply.chartIndex;
            if (typeof activeReply.pointIndex === 'number') turnBody.reply_to.point_index = activeReply.pointIndex;
            if (typeof activeReply.seriesIndex === 'number') turnBody.reply_to.series_index = activeReply.seriesIndex;
        }
        var queuedRefs = opts && opts.queuedRefs;
        if (queuedRefs && queuedRefs.length && page.chart) page.chart = JSON.parse(JSON.stringify(page.chart));
        submitText(turnBody, activeReply, queuedRefs);
    }

    function submitText(turnBody, activeReply, queuedRefs) {
        if (sessionId) _bgErrors.delete(String(sessionId));
        clearClarify();
        clearIncompleteTurnNotices();
        finishTurnWork();
        _turnStartedAt = Date.now();
        var text = turnBody.message, userEl = appendUser(text, activeReply);
        closeAssistant();
        _gotText = false;
        byId('assistantSystemStatus').hidden = true;
        _prov = [];
        runTurn(turnBody, function (e) {
            var queued = queuedRefs && queuedRefs.length;
            var restoreDraft = !input().value && !_replyTo;
            if (restoreDraft) restoreQueuedOrigins(queuedRefs);
            if (!_gotText && activeReply && (!queued || restoreDraft)) {
                _replyTo = activeReply;
                var rb = byId('assistantReplyBar'), re = byId('assistantReplyExcerpt');
                if (re) re.textContent = activeReply.excerpt;
                if (rb) rb.hidden = false;
                syncReplyButtons();
            }
            var retryTurn;
            if (queued) {
                var restoredRefs = restoreDraft && JSON.stringify(contextRefs);
                var restoredReply = _replyTo, restoredChart = _chart;
                retryTurn = function () {
                    // Clear only the untouched draft that this failure refilled.
                    if (restoreDraft && input().value === text && _replyTo === restoredReply && _chart === restoredChart &&
                        JSON.stringify(contextRefs) === restoredRefs) {
                        clearSentDraft(true);
                        if (restoredReply) clearReplyTo();
                    }
                    submitText(turnBody, activeReply, queuedRefs);
                };
            }
            if (e.code === 'active_report_changed') failTurn(text, userEl, e.message, e.detail, e.code);
            else if (workspace && (e.isAuth || e.status === 403 || e.status === 404)) { revokeVisible(); appendErrorBanner(e.message); }
            else if (e && e.isAuth) appendLoginPrompt();
            else failTurn(text, userEl, workspace && !e.status && !e.fromServer
                ? 'Reply outcome unconfirmed. Check conversation history before trying again.'
                : e.message || String(e), e.detail, workspace && !e.status && !e.fromServer ? 'reply_unconfirmed' : e.code, retryTurn, queued && !restoreDraft);
        }, queuedRefs);
    }

    function pumpSseResponse(resp, hooks) {
        var reader = resp.body.getReader(), decoder = new TextDecoder(), buffer = '';
        if (hooks.onReader) hooks.onReader(reader);
        function pump() {
            return reader.read().then(function (chunk) {
                if (hooks.isCancelled && hooks.isCancelled()) return;
                if (chunk.done) {
                    if (hooks.onEof) hooks.onEof();
                    return;
                }
                buffer += decoder.decode(chunk.value, { stream: true });
                buffer = parseFrames(buffer, function (ev) {
                    if (hooks.onEvent) hooks.onEvent(ev);
                });
                return pump();
            });
        }
        return pump();
    }
    function sseErrorRecord(ev) {
        return {
            message: errorText(ev.code, ev.message), detail: ev.detail, code: ev.code,
            status: ev.code === 'access_changed' ? 403 : undefined, fromServer: true
        };
    }
    function runTurn(body, failed, queuedRefs) {
        body.purpose = purpose();
        setBusy(true);
        var serial = ++_turnSerial;
        var complete = false, receivedWait = false, turnFailed = false, turnSid = null;
        var detachedWaiting = false, detachedPending = null, detachedError = null, receivedTerminal = false;
        var controller = _abort = new AbortController();
        controller.unsentMessage = body.message;
        var signal = controller.signal;
        var timeout = setTimeout(function () { controller.abort(); }, ((_deadline || 120) + 15) * 1000);
        function isDetached() {
            var bg = turnSid && _bgStreams.get(turnSid);
            return !!(bg && bg.abort === controller);
        }
        function postTurn(sid, retried) {
            controller.unsentMessage = null;
            return _fetch(API_BASE + '/sessions/' + sid + '/message', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                signal: signal, body: JSON.stringify(body)
            }).then(function (resp) {
                if ((serial !== _turnSerial && !isDetached()) || !resp) return;
                if (resp.status === 401) throw AuthError();
                if (!resp.ok) {
                    return chatFailure(resp).then(function (j) {
                        if (resp.status === 409 && j && j.code === 'busy' && !retried && _stoppedSid === String(sid)) {
                            _stoppedSid = null;
                            return cancelServerTurn(sid).then(function () {
                                if (serial !== _turnSerial && !isDetached()) return;
                                return postTurn(sid, true);
                            });
                        }
                        if (_stoppedSid === String(sid)) _stoppedSid = null;
                        var error = httpError(resp.status, j);
                        if (resp.status >= 500 && !(resp.status === 503 && j && (j.code === 'chat_busy' || j.code === 'unavailable'))) {
                            error.code = 'reply_unconfirmed';
                            error.message = 'Reply outcome unconfirmed. Check conversation history before trying again.';
                        }
                        throw error;
                    });
                }
                if (_stoppedSid === String(sid)) _stoppedSid = null;
                return resp;
            });
        }
        return Promise.resolve(_cancelPromise).then(function () {
            if (serial !== _turnSerial) return;
            return ensureSession(signal);
        }).then(function (sid) {
            if (!sid) return;
            if (serial !== _turnSerial) {
                if (controller._detachedFromCreation) {
                    turnSid = String(sid);
                    _bgStreams.set(turnSid, { sid: turnSid, abort: controller, reader: null });
                    if (workspaceUI && workspaceUI.onTurnStart) workspaceUI.onTurnStart(turnSid);
                    return postTurn(sid, false);
                }
                return;
            }
            turnSid = String(sid);
            if (workspaceUI && workspaceUI.onTurnStart) workspaceUI.onTurnStart(turnSid);
            return postTurn(sid, false);
        }).then(function (resp) {
            if ((serial !== _turnSerial && !isDetached()) || !resp) return;
            return pumpSseResponse(resp, {
                onReader: function (r) {
                    if (serial === _turnSerial) _reader = r;
                    else if (isDetached()) _bgStreams.get(turnSid).reader = r;
                },
                isCancelled: function () { return serial !== _turnSerial && !isDetached(); },
                onEof: function () {
                    if (serial === _turnSerial && !complete && !_source && !receivedTerminal) {
                        throw new Error('Stream ended unexpectedly');
                    }
                    if (isDetached() && !complete && !receivedTerminal && !detachedError) {
                        detachedError = { message: 'Reply outcome unconfirmed. Check conversation history before trying again.' };
                    }
                },
                onEvent: function (ev) {
                    if (ev.type === 'done' || ev.type === 'source_wait' || ev.type === 'private_run_wait' || ev.type === 'error') {
                        receivedTerminal = true;
                    }
                    if (serial === _turnSerial) {
                        if (ev.type === 'source_wait' || ev.type === 'private_run_wait') receivedWait = true;
                        handleEvent(ev);
                        if (ev.type === 'done') complete = true;
                        return;
                    }
                    if (ev.type === 'done') complete = true;
                    else if (ev.type === 'source_wait') { detachedWaiting = true; detachedPending = ev; }
                    else if (ev.type === 'private_run_wait') { detachedWaiting = true; detachedPending = Object.assign({}, ev, { kind: 'private' }); }
                    else if (ev.type === 'error') detachedError = sseErrorRecord(ev);
                }
            });
        }).catch(function (e) {
            if (serial !== _turnSerial) {
                if (controller._detachedFromCreation && !turnSid && workspaceUI && workspaceUI.restoreNewDraft) {
                    workspaceUI.restoreNewDraft(body.message);
                }
                if (isDetached() && !detachedError) {
                    detachedError = {
                        message: (e && e.message) || 'Reply outcome unconfirmed. Check conversation history before trying again.',
                        detail: e && e.detail, code: e && e.code, status: e && e.status, fromServer: !!(e && e.fromServer)
                    };
                }
                return;
            }
            if (turnSid && _stoppedSid === turnSid) _stoppedSid = null;
            complete = false;
            turnFailed = true;
            if (_reader) _reader.cancel().catch(function () {});
            if (failed) failed(e);
        }).then(function () {
            clearTimeout(timeout);
            if (isDetached()) {
                _bgStreams.delete(turnSid);
                var viewingDetached = String(sessionId) === turnSid;
                if (detachedPending) {
                    if (viewingDetached) {
                        if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(turnSid, { reload: true, waiting: true });
                    } else {
                        startBgPending(turnSid, detachedPending);
                        if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(turnSid, { waiting: true });
                    }
                    return;
                }
                if (workspaceUI && workspaceUI.onTurnEnd) {
                    workspaceUI.onTurnEnd(turnSid, { reload: viewingDetached && !detachedError, waiting: detachedWaiting, error: !!detachedError });
                }
                if (detachedError) {
                    if (viewingDetached) {
                        hideThinking(); closeAssistant(); _abort = null; _reader = null; setBusy(!!_source);
                        if (workspace && (detachedError.status === 403 || detachedError.status === 404)) { revokeVisible(); appendErrorBanner(detachedError.message); }
                        else {
                            var errText = workspace && !detachedError.status && !detachedError.fromServer
                                ? 'Reply outcome unconfirmed. Check conversation history before trying again.'
                                : detachedError.message;
                            if (!input().value.trim() && body.message) {
                                restoreQueuedOrigins(queuedRefs);
                                input().value = body.message;
                                input().dispatchEvent(new Event('input'));
                            }
                            appendErrorBanner(errText);
                        }
                    } else {
                        _bgErrors.delete(turnSid);
                        _bgErrors.set(turnSid, { error: detachedError, draftMessage: body.message || '', queuedRefs: queuedRefs });
                        while (_bgErrors.size > 25) _bgErrors.delete(_bgErrors.keys().next().value);
                    }
                }
                return;
            }
            if (serial !== _turnSerial) return;
            if (turnSid && workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(turnSid, { waiting: receivedWait || !!_source, error: turnFailed });
            else if (workspaceUI) workspaceUI.refresh();
            hideThinking(); closeAssistant();
            _abort = null; _reader = null;
            setBusy(!!_source);
            if (_source) pollSourceSoon();
            return complete;
        });
    }

    // Source reads have one caller-owned status request and never replay a user message.
    var _source = null, _sourceSerial = 0, _sourceTimer = null, _sourceAbort = null;
    var _sourceDelay = 1000, _sourceProgress = null, _sourceResuming = false;
    function sourceStatus(text) {
        var stick = isNearBottom();
        if (!_sourceProgress || !_sourceProgress.isConnected) {
            _sourceProgress = el('div', 'assistant-source-progress');
            _sourceProgress.setAttribute('role', 'status');
            byId('assistantActivity').appendChild(_sourceProgress);
            byId('assistantActivity').hidden = false;
        }
        byId('assistantActivity').childNodes.forEach(function (n) { if (n.nodeType === 3) n.remove(); });
        _sourceProgress.textContent = text;
        if (_activeWork && _activeWork.isConnected) {
            _activeWork._liveNote = text;
            updateWorkSummary(_activeWork, true);
        }
        if (stick) scrollDown(true);
    }
    function validPendingFor(sid, pending) {
        if (!sid || !pending || typeof pending.id !== 'string' || typeof pending.status_url !== 'string') return null;
        try {
            var url = new URL(pending.status_url, location.href);
            var expected = API_BASE + '/sessions/' + sid + (pending.kind === 'private' ? '/private-runs/' : '/source-queries/') + pending.id;
            if (url.origin !== location.origin || url.pathname !== expected || url.search || url.hash ||
                !/^[0-9a-f-]{36}$/i.test(pending.id) || url.username || url.password) return null;
            return { id: pending.id, status_url: url.pathname, session: sid, kind: pending.kind, server_owned: pending.server_owned === true, continuing: !!pending.continuing, reconcile: !!pending.reconcile, cancelSent: !!pending.cancelSent };
        } catch (e) { return null; }
    }
    function validSource(pending) {
        return validPendingFor(sessionId, pending);
    }
    function runDetachedResume(sid, resumeBody) {
        var controller = new AbortController();
        var bgEntry = { sid: sid, abort: controller, reader: null };
        _bgStreams.set(sid, bgEntry);
        var complete = false, receivedTerminal = false, nextPending = null, detachedError = null;
        var timeout = setTimeout(function () { controller.abort(); }, ((_deadline || 120) + 15) * 1000);
        var reqBody = Object.assign({ purpose: purpose() }, resumeBody);
        _fetch(API_BASE + '/sessions/' + sid + '/message', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            signal: controller.signal, body: JSON.stringify(reqBody)
        }).then(function (resp) {
            if (_bgStreams.get(sid) !== bgEntry || !resp) return;
            if (resp.status === 401) throw AuthError();
            if (!resp.ok) return resp.json().catch(function () { return {}; }).then(function (j) { throw httpError(resp.status, j); });
            return pumpSseResponse(resp, {
                onReader: function (r) { bgEntry.reader = r; },
                isCancelled: function () { return _bgStreams.get(sid) !== bgEntry; },
                onEof: function () {
                    if (!complete && !receivedTerminal && !detachedError) {
                        detachedError = { message: 'Reply outcome unconfirmed. Check conversation history before trying again.' };
                    }
                },
                onEvent: function (ev) {
                    if (ev.type === 'done' || ev.type === 'source_wait' || ev.type === 'private_run_wait' || ev.type === 'error') {
                        receivedTerminal = true;
                    }
                    if (ev.type === 'done') complete = true;
                    else if (ev.type === 'source_wait') nextPending = ev;
                    else if (ev.type === 'private_run_wait') nextPending = Object.assign({}, ev, { kind: 'private' });
                    else if (ev.type === 'error') detachedError = sseErrorRecord(ev);
                }
            });
        }).catch(function (e) {
            if (_bgStreams.get(sid) !== bgEntry) return;
            if (!detachedError) {
                detachedError = {
                    message: (e && e.message) || 'Reply outcome unconfirmed. Check conversation history before trying again.',
                    detail: e && e.detail, code: e && e.code, status: e && e.status, fromServer: !!(e && e.fromServer)
                };
            }
        }).then(function () {
            clearTimeout(timeout);
            if (_bgStreams.get(sid) !== bgEntry) return;
            _bgStreams.delete(sid);
            var viewing = String(sessionId) === sid;
            if (nextPending) {
                if (viewing) {
                    if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(sid, { reload: true, waiting: true });
                } else {
                    startBgPending(sid, nextPending);
                    if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(sid, { waiting: true });
                }
                return;
            }
            if (workspaceUI && workspaceUI.onTurnEnd) {
                workspaceUI.onTurnEnd(sid, { reload: viewing && !detachedError, error: !!detachedError || (!complete && !receivedTerminal) });
            }
            if (detachedError) {
                if (viewing) {
                    hideThinking(); closeAssistant(); _abort = null; _reader = null; setBusy(!!_source);
                    if (workspace && (detachedError.status === 403 || detachedError.status === 404)) { revokeVisible(); appendErrorBanner(detachedError.message); }
                    else {
                        var errText = workspace && !detachedError.status && !detachedError.fromServer
                            ? 'Reply outcome unconfirmed. Check conversation history before trying again.'
                            : detachedError.message;
                        appendErrorBanner(errText);
                    }
                } else {
                    _bgErrors.delete(sid);
                    _bgErrors.set(sid, { error: detachedError, draftMessage: '' });
                    while (_bgErrors.size > 25) _bgErrors.delete(_bgErrors.keys().next().value);
                }
            }
        });
    }
    function startBgPending(sid, pending) {
        var key = sid ? String(sid) : '';
        var next = validPendingFor(key, pending);
        if (!key || !next) return;
        var existing = _bgPending.get(key);
        if (existing && existing.id === next.id && !!existing.reconcile === !!next.reconcile) return;
        clearBgPending(key);
        var entry = { id: next.id, status_url: next.status_url, session: key, kind: next.kind, server_owned: next.server_owned, continuing: !!next.continuing, reconcile: !!next.reconcile, delay: 1000, timer: null, abort: null, cancelled: false };
        _bgPending.set(key, entry);
        if (workspaceUI && workspaceUI.onTurnStart) workspaceUI.onTurnStart(key);
        pollBgPendingSoon(key);
    }
    function pollBgPendingSoon(sid) {
        var key = sid ? String(sid) : '';
        var entry = _bgPending.get(key);
        if (!entry || entry.cancelled || entry.timer || entry.abort || document.hidden || String(sessionId) === key) return;
        entry.timer = setTimeout(function () { entry.timer = null; pollBgPending(key); }, entry.delay);
    }
    function pollBgPending(sid) {
        var key = sid ? String(sid) : '';
        var entry = _bgPending.get(key);
        if (!entry || entry.cancelled || entry.abort || document.hidden || String(sessionId) === key) return;
        var controller = entry.abort = new AbortController();
        var timeout = setTimeout(function () { controller.abort(); }, 15000);
        var pollUrl = entry.reconcile ? (API_BASE + '/sessions/' + encodeURIComponent(key) + '?status=1') : entry.status_url;
        _fetch(pollUrl, { signal: controller.signal, cache: 'no-store' }).then(function (r) {
            if (!r.ok) { var error = new Error('Source status is unavailable (' + r.status + ').'); error.status = r.status; throw error; }
            return r.json();
        }).then(function (j) {
            if (entry.cancelled || _bgPending.get(key) !== entry || controller.signal.aborted || document.hidden || String(sessionId) === key) return;
            if (entry.reconcile) {
                if (String(j.id) !== key || typeof j.in_flight !== 'boolean') throw new Error('Conversation status did not match this read.');
                entry.delay = Math.min(5000, Math.round(entry.delay * 1.25));
                var pending = entry.kind === 'private' ? j.private_run_pending : j.source_pending;
                if (entry.kind === 'private' && j.private_continuation && j.in_flight) return;
                if (pending && pending.id === entry.id) {
                    if (!entry.server_owned) { entry.reconcile = false; entry.delay = 1000; }
                    return;
                }
                if (entry.server_owned && j.in_flight) return;
                clearBgPending(key);
                if (j.private_run_pending || j.source_pending) {
                    var nxt = j.source_pending || Object.assign({}, j.private_run_pending, { kind: 'private' });
                    startBgPending(key, nxt);
                    return;
                }
                if (j.in_flight) {
                    if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(key, { waiting: true });
                    return;
                }
                if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(key, {});
                return;
            }
            if (j.id !== entry.id) throw new Error('Source status did not match this read.');
            entry.delay = Math.min(5000, Math.round(entry.delay * 1.25));
            if (j.state === 'accepted' || j.state === 'running') return;
            if (['succeeded', 'failed', 'cancelled', 'unconfirmed'].indexOf(j.state) >= 0) {
                if (entry.server_owned) { entry.reconcile = true; return; }
                clearBgPending(key);
                if (entry.continuing) {
                    if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(key, {});
                } else {
                    var body = {};
                    body[entry.kind === 'private' ? 'resume_private_run' : 'resume_source_query'] = entry.id;
                    runDetachedResume(key, body);
                }
            } else throw new Error('Unknown source read state.');
        }).catch(function (e) {
            if (entry.cancelled || _bgPending.get(key) !== entry || entry.abort !== controller ||
                document.hidden || String(sessionId) === key) return;
            if (e.status && e.status < 500 && e.status !== 429) {
                clearBgPending(key);
                _bgErrors.delete(key);
                _bgErrors.set(key, { error: { message: e.message, status: e.status, fromServer: true }, draftMessage: '' });
                while (_bgErrors.size > 25) _bgErrors.delete(_bgErrors.keys().next().value);
                if (workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(key, { error: true });
                return;
            }
            entry.delay = Math.min(10000, Math.round(entry.delay * 1.5));
        }).finally(function () {
            clearTimeout(timeout);
            if (entry.abort === controller) entry.abort = null;
            if (!entry.cancelled && _bgPending.get(key) === entry) pollBgPendingSoon(key);
        });
    }
    function sourceVisible() { return panel.isConnected && isOpen() && !document.hidden; }
    function pauseSource() {
        ++_sourceSerial;
        clearTimeout(_sourceTimer); _sourceTimer = null;
        if (_sourceAbort) _sourceAbort.abort();
        _sourceAbort = null;
        if (_sourceResuming) { if (_source) _source.reconcile = true; stop(); _sourceResuming = false; }
    }
    function clearSource() {
        pauseSource(); _source = null; _sourceDelay = 1000;
        if (_sourceProgress) _sourceProgress.remove();
        _sourceProgress = null; setBusy(false);
    }
    function waitForSource(pending) {
        var next = validSource(pending);
        if (!next) { sourceStatus('The source read returned an invalid status address.'); return; }
        if (_source && _source.id === next.id) return;
        _sourceResuming = false;
        clearSource(); _source = next;
        hideThinking(); sourceStatus(next.kind === 'private' ? 'Private work queued…' : 'Source read queued…'); setBusy(true);
    }
    function pollSourceSoon() {
        if (!_source || !sourceVisible() || _sourceAbort || _sourceTimer || _sourceResuming) return;
        if (_source.reconcile) { reconcileSource(_source); return; }
        _sourceTimer = setTimeout(function () { _sourceTimer = null; pollSource(); }, _sourceDelay);
    }
    function pollSource() {
        if (!_source || !sourceVisible() || _sourceAbort) return;
        var pending = _source, serial = _sourceSerial, controller = _sourceAbort = new AbortController();
        var timeout = setTimeout(function () { controller.abort(); }, 15000);
        function current() { return serial === _sourceSerial && _source === pending && sessionId === pending.session; }
        _fetch(pending.status_url, { signal: controller.signal, cache: 'no-store' }).then(function (r) {
            if (!r.ok) { var error = new Error('Source status is unavailable (' + r.status + ').'); error.status = r.status; throw error; }
            return r.json();
        }).then(function (j) {
            if (!current()) return;
            if (j.id !== pending.id) throw new Error('Source status did not match this read.');
            _sourceDelay = Math.min(2000, Math.round(_sourceDelay * 1.25));
            if (j.state === 'accepted' || j.state === 'running') {
                sourceStatus(j.cancel_requested ? 'Cancellation requested. Waiting for confirmation…' : pending.kind === 'private' ? (j.state === 'accepted' ? 'Private work queued…' : 'Building private work…') : j.state === 'accepted' ? 'Source read queued…' : 'Reading source data…');
            } else if (['succeeded', 'failed', 'cancelled', 'unconfirmed'].indexOf(j.state) >= 0) {
                if (pending.server_owned) {
                    pending.reconcile = true;
                    sourceStatus('Preparing your answer…');
                } else {
                    clearTimeout(timeout); _sourceAbort = null;
                    resumeSource(pending);
                }
            } else throw new Error('Unknown source read state.');
        }).catch(function (e) {
            if (!current()) return;
            if (e.status && e.status < 500 && e.status !== 429) {
                if (workspace) revokeVisible();
                clearSource(); sourceStatus(e.message); return;
            }
            _sourceDelay = Math.min(10000, _sourceDelay * 1.5);
            sourceStatus('Source status connection interrupted. Reconnecting automatically…');
        }).finally(function () {
            clearTimeout(timeout);
            if (!current()) return;
            if (_sourceAbort === controller) _sourceAbort = null;
            pollSourceSoon();
        });
    }
    function resumeSource(pending) {
        if (_source !== pending || !sourceVisible()) return;
        _sourceResuming = true;
        sourceStatus('Preparing your answer…');
        var serial = _sourceSerial;
        // A response may be lost after the server resumed. Reconcile the persisted
        // session before another resume attempt; never send the original question.
        var resumeBody = {}; resumeBody[pending.kind === 'private' ? 'resume_private_run' : 'resume_source_query'] = pending.id;
        runTurn(resumeBody, function (e) {
            if (_source !== pending || serial !== _sourceSerial) return;
            if (workspace && (e.isAuth || e.status === 403 || e.status === 404)) { revokeVisible(); sourceStatus(e.message); return; }
            pending.reconcile = true;
            if (e.status && e.status !== 409 && e.status < 500) pending.error = e.message;
        }).then(function (complete) {
            if (_source !== pending || serial !== _sourceSerial) { pollSourceSoon(); return; }
            _sourceResuming = false;
            pending.delivered = complete === true;
            if (pending.reconcile || pending.kind === 'private') {
                pending.reconcile = false;
                reconcileSource(pending);
            } else { clearSource(); }
        });
    }
    function reconcileSource(pending) {
        if (!sourceVisible() || _sourceAbort || _sourceResuming || _source !== pending) return;
        pending.reconcile = true;
        var serial = _sourceSerial, controller = _sourceAbort = new AbortController();
        var timeout = setTimeout(function () { controller.abort(); }, 15000);
        var sessionUrl = API_BASE + '/sessions/' + encodeURIComponent(pending.session);
        var statusOnly = !!workspace;
        function current() {
            return serial === _sourceSerial && _source === pending && sessionId === pending.session && sourceVisible();
        }
        function read(url) {
            return _fetch(url, { signal: controller.signal, cache: 'no-store' }).then(function (r) {
                if (!r.ok) {
                    var error = new Error('This conversation is no longer accessible. Start a new conversation.');
                    error.status = r.status;
                    throw error;
                }
                return r.json();
            });
        }
        function observe(s, hasTranscript) {
            if (!current() || controller.signal.aborted) return;
            if (String(s.id) !== String(pending.session) || (!hasTranscript && typeof s.in_flight !== 'boolean')) {
                throw new Error('Conversation status did not match this read.');
            }
            if (pending.kind === 'private' && s.private_continuation && !s.in_flight) {
                clearSource(); sourceStatus('The explanation outcome is unconfirmed. It cannot be safely repeated.'); return;
            }
            var outstanding = pending.kind === 'private' ? s.private_run_pending : s.source_pending;
            if (outstanding && outstanding.id === pending.id) {
                if (pending.error) { var error = pending.error; clearSource(); sourceStatus(error); return; }
                if (pending.server_owned) return;
                pending.reconcile = false; _sourceDelay = Math.min(10000, _sourceDelay * 1.5); return;
            }
            if (s.in_flight) {
                pending.continuing = true;
                sourceStatus('Preparing your answer…');
                return;
            }
            // Follow chained server-owned reads without loading intermediate history.
            if (s.source_pending && s.source_pending.server_owned) {
                waitForSource(s.source_pending); pollSourceSoon(); return;
            }
            // A complete stream already rendered this continuation. Keep
            // its live tables, keyboard focus and inner scroll positions.
            var render = !pending.delivered || s.source_pending || s.private_run_pending;
            if (render && !hasTranscript) {
                return read(sessionUrl).then(function (full) { return observe(full, true); });
            }
            var revealId = render && s.interrupted_source_query_id;
            var savedScrollTop = revealId && !isNearBottom() ? messages().scrollTop : null;
            clearSource();
            if (render) {
                messages().innerHTML = ''; renderTranscript(s.transcript || [], s.interrupted_source_query_id);
            }
            renderPins();
            syncReplyButtons();
            if (s.source_continuation_error) appendErrorBanner(sourceContinuationError(s));
            else if (pending.server_owned && s.continuation_interrupted && !s.source_pending && !s.private_run_pending && !s.private_continuation) {
                appendIncompleteTurnNotice({ interrupted: true });
            }
            if (s.source_pending) { waitForSource(s.source_pending); pollSourceSoon(); }
            if (s.private_run_pending) { waitForSource(Object.assign({}, s.private_run_pending, { kind: 'private' })); pollSourceSoon(); }
            if (s.private_continuation) {
                waitForSource(Object.assign({}, s.private_continuation, { kind: 'private', continuing: true, reconcile: true }));
                sourceStatus('Preparing your answer…'); pollSourceSoon();
            }
            if (!_source && workspaceUI && workspaceUI.onTurnEnd) workspaceUI.onTurnEnd(pending.session, {});
            if (revealId) {
                _lastTranscriptSig = transcriptSignature(s);
                if (savedScrollTop !== null) {
                    cancelScrollDown();
                    messages().scrollTop = savedScrollTop;
                } else {
                    revealInterruptedQuery(revealId);
                }
            }
        }
        read(sessionUrl + (statusOnly ? '?status=1' : ''))
            .then(function (s) { return observe(s, !statusOnly); })
            .catch(function (e) {
                if (current()) {
                    if (e.status && e.status < 500 && e.status !== 429) { if (workspace) revokeVisible(); clearSource(); sourceStatus(e.message); return; }
                    pending.reconcile = true;
                    sourceStatus('Reconnecting to the conversation automatically…');
                }
            }).finally(function () {
                clearTimeout(timeout);
                if (serial !== _sourceSerial || _source !== pending) return;
                _sourceAbort = null;
                if (!current()) return;
                if (pending.reconcile) {
                    var reconcileDelay = pending.error ? 5000 : pending.continuing ? _sourceDelay : 1000;
                    if (pending.continuing && !pending.error) _sourceDelay = Math.min(2000, Math.round(_sourceDelay * 1.25));
                    _sourceTimer = setTimeout(function () { _sourceTimer = null; reconcileSource(pending); }, reconcileDelay);
                } else pollSourceSoon();
            });
    }
    function cancelSource() {
        if (!_source || _source.cancelSent) return;
        var pending = _source;
        if (pending.continuing || _sourceResuming) {
            if (_sourceResuming && _abort) {
                stop(true);
                _sourceResuming = false;
            } else {
                pauseSource();
                cancelServerTurn(pending.session);
            }
            pending.reconcile = true;
            pending.cancelSent = true;
            sourceStatus('Stopping…'); pollSourceSoon(); return;
        }
        pauseSource(); pending.cancelSent = true;
        sourceStatus('Cancellation requested. Waiting for the source to confirm…');
        // The write is sent once, including when its outcome is unknown.
        var controller = new AbortController(), timeout = setTimeout(function () { controller.abort(); }, 15000);
        _fetch(pending.status_url, { method: 'POST', signal: controller.signal }).catch(function () {
            if (_source === pending) sourceStatus('Cancellation outcome unconfirmed. Checking source status…');
        }).finally(function () { clearTimeout(timeout); if (_source === pending) pollSourceSoon(); });
    }
    document.addEventListener('visibilitychange', function () {
        if (document.hidden) {
            if (!workspace || !_sourceResuming) pauseSource();
            _bgPending.forEach(function (entry) {
                clearTimeout(entry.timer); entry.timer = null;
                if (entry.abort) { entry.abort.abort(); entry.abort = null; }
            });
        } else {
            if (_source && _source.reconcile) reconcileSource(_source);
            else if (_source) pollSourceSoon();
            else if (busy && !_abort && sessionId) loadSession(sessionId, { silent: true, preserveScroll: true, refsKnown: true }).catch(function () {});
            _bgPending.forEach(function (_, sid) {
                if (String(sessionId) !== sid) pollBgPendingSoon(sid);
            });
        }
    });
    window.addEventListener('pagehide', function () { if (!workspace) { pauseSource(); stop(); } });
    window.addEventListener('pageshow', function () { pollSourceSoon(); });

    function renderSourceEvidence(pv, opts) {
        opts = (opts && typeof opts === 'object') ? opts : {};
        if (!pv || (pv.kind !== 'source_query' && pv.kind !== 'metric_query') || !(pv.query_id || pv.evidence_id)) return;
        var approved = pv.kind === 'metric_query';
        var id = String(pv.query_id || pv.evidence_id);
        if (Array.from(messages().querySelectorAll('[data-source-query]')).some(function (node) { return node.dataset.sourceQuery === id; })) return;
        var stick = isNearBottom();
        var card = el('section', 'assistant-source-evidence' + (approved ? '' : ' assistant-source-evidence-exploratory')); card.dataset.sourceQuery = id;
        card.setAttribute('aria-label', approved ? 'Approved calculation evidence' : 'Exploratory query evidence');
        var previewRows = Array.isArray(pv.rows) ? pv.rows : [];
        var rowCount = pv.rows_returned == null ? previewRows.length : pv.rows_returned;
        var isPreviewClipped = Boolean(pv.preview_truncated) || rowCount > previewRows.length;
        var rowCountText = typeof rowCount === 'number' && rowCount.toLocaleString ? rowCount.toLocaleString() : String(rowCount);
        var rowMeta = isPreviewClipped
            ? rowCountText + (rowCount === 1 ? ' row returned' : ' rows returned') + ' (showing ' + String(previewRows.length) + ')' + (pv.truncated ? ' · Truncated result' : '')
            : String(rowCount) + (rowCount === 1 ? ' row returned' : ' rows returned') + (pv.truncated ? ' · Truncated result' : '');
        if (!approved && pv.source_name) card.dataset.sourceName = String(pv.source_name);
        var target = card;
        if (approved) {
            card.appendChild(el('strong', '', 'Approved calculation'));
            card.appendChild(el('p', '', pv.metric_id + ' · ' + (pv.currency || pv.unit || '') + ' · ' + (pv.completeness || '')));
            card.appendChild(el('p', '', 'Period: ' + ((pv.period || {}).start || '') + ' to ' + ((pv.period || {}).end || '') + ' (end excluded) · ' + (pv.timezone || '')));
            card.appendChild(el('p', '', 'Filters: ' + (fmtVal(pv.filters) || 'none')));
            card.appendChild(el('p', 'assistant-source-meta', ((pv.executed_at || pv.generated_at) ? fmtWhen(pv.executed_at || pv.generated_at) + ' · ' : '') + rowMeta));
        } else {
            var disclosure = el('details', 'assistant-source-disclosure');
            disclosure.open = !!opts.expanded;
            var topSummary = el('summary', 'assistant-source-summary');
            topSummary.appendChild(el('strong', '', 'Exploratory query'));
            var summaryBits = [];
            if (pv.source_name) summaryBits.push(String(pv.source_name));
            summaryBits.push(rowMeta);
            topSummary.appendChild(el('span', 'assistant-source-meta', summaryBits.join(' · ')));
            disclosure.appendChild(topSummary);
            if (pv.executed_at || pv.generated_at) {
                disclosure.appendChild(el('p', 'assistant-source-meta', fmtWhen(pv.executed_at || pv.generated_at)));
            }
            card.appendChild(disclosure);
            target = disclosure;
        }
        var wrap = el('div', 'assistant-source-table'); wrap.tabIndex = 0;
        wrap.setAttribute('role', 'region'); wrap.setAttribute('aria-label', approved ? 'Calculated values' : 'Source query result');
        var table = el('table'), caption = el('caption', '', approved ? 'Calculated values' : 'Source query result'); table.appendChild(caption);
        var columns = Array.isArray(pv.columns) ? pv.columns.slice(0, 50) : [];
        var head = el('thead'), header = el('tr');
        columns.forEach(function (c) { var th = el('th', '', String(c).slice(0, 256)); th.scope = 'col'; header.appendChild(th); });
        head.appendChild(header); table.appendChild(head);
        var body = el('tbody'), rows = Array.isArray(pv.rows) ? pv.rows.slice(0, 200) : [];
        rows.forEach(function (row) {
            var tr = el('tr');
            columns.forEach(function (c, i) {
                var value = Array.isArray(row) ? row[i] : row && typeof row === 'object' ? row[c] : null;
                var text = value == null ? '—' : String(value);
                tr.appendChild(el('td', '', text.length > 2048 ? text.slice(0, 2048) + '…' : text));
            });
            body.appendChild(tr);
        });
        table.appendChild(body); wrap.appendChild(table); target.appendChild(wrap);
        if (!rows.length) target.appendChild(el('p', '', 'No rows returned.'));
        if (isPreviewClipped) target.appendChild(el('p', 'assistant-source-meta', 'Showing first ' + String(previewRows.length) + ' of ' + rowCountText + ' rows in chat; full snapshot is available to analysis and reports.'));
        else if ((pv.rows || []).length > 200 || (pv.columns || []).length > 50) target.appendChild(el('p', '', 'Evidence preview limited to 200 rows and 50 columns.'));
        var sql = el('details'), summary = el('summary', '', approved ? 'Calculation evidence' : 'SQL used'); sql.appendChild(summary);
        var details = approved ? {report: pv.report, dataset: pv.dataset_id, build: pv.build_id, source_revision: pv.source_revision, definition: pv.definition_hash, fingerprint: pv.fingerprint} : pv.query;
        sql.appendChild(el('pre', '', String(approved ? JSON.stringify(details, null, 2) : details || '').slice(0, 16384))); target.appendChild(sql);
        if (approved) {
            messages().appendChild(card);
            if (stick) scrollDown(true);
            return;
        }
        var work = ensureTurnWork({ working: !opts.historical, startedAt: _turnStartedAt || Date.now() });
        var container = work.querySelector('.assistant-turn-work-body');
        var prev = container.lastElementChild;
        function updateGroupSummary(group) {
            var list = group.querySelector('.assistant-source-group-list');
            var cards = list ? Array.from(list.children) : [];
            var sources = [];
            cards.forEach(function (item) {
                var s = item.dataset.sourceName;
                if (s && sources.indexOf(s) < 0) sources.push(s);
            });
            var meta = group.querySelector('.assistant-source-group-summary .assistant-source-meta');
            if (meta) meta.textContent = (sources.length ? sources.join(', ') + ' · ' : '') + String(cards.length) + ' queries';
        }
        if (prev && prev.classList.contains('assistant-source-group')) {
            prev.querySelector('.assistant-source-group-list').appendChild(card);
            updateGroupSummary(prev);
        } else if (prev && prev.classList.contains('assistant-source-evidence-exploratory')) {
            var group = el('details', 'assistant-source-group');
            var gSum = el('summary', 'assistant-source-group-summary');
            gSum.appendChild(el('strong', '', 'Exploratory queries'));
            gSum.appendChild(el('span', 'assistant-source-meta', ''));
            group.appendChild(gSum);
            var list = el('div', 'assistant-source-group-list');
            container.replaceChild(group, prev);
            list.appendChild(prev);
            list.appendChild(card);
            group.appendChild(list);
            updateGroupSummary(group);
        } else {
            container.appendChild(card);
        }
        if (opts.expanded) {
            var group = card.closest('.assistant-source-group');
            if (group) group.open = true;
            work.open = true;
        }
        updateWorkSummary(work, !opts.historical);
        if (stick) scrollDown(true);
    }

    // Candidate bytes stay server-side; only the bounded normalized data is read.
    var _resultReads = [], _resultCards = [], _resultAbort = null, _resultSerial = 0, _resultTimer = null;
    function clearPrivateReads() {
        ++_resultSerial; _resultReads = []; _resultCards = []; clearTimeout(_resultTimer); _resultTimer = null;
        if (_resultAbort) _resultAbort.abort(); _resultAbort = null;
    }
    function privateCardVisible(item) {
        var bounds = messages().getBoundingClientRect(), card = item.card.getBoundingClientRect();
        return item.card.isConnected && card.bottom > bounds.top && card.top < bounds.bottom;
    }
    function readVisiblePrivateResults() {
        if (!sourceVisible()) return;
        var visible = _resultCards.filter(function (item) {
            return !item.loaded && !item.loading && privateCardVisible(item);
        });
        // A scroll takes priority over queued prefetches and earlier positions.
        _resultReads = visible.concat(_resultReads.filter(function (item) { return visible.indexOf(item) < 0; }));
        readPrivateNext();
    }
    function buildOutputCard(card, opts) {
        var isAnalysis = opts.kind === 'analysis' || opts.kind === 'analysis_document';
        card.classList.add('assistant-output-card');
        if (isAnalysis) card.classList.add('is-analysis');
        var icon = el('span', 'assistant-output-icon');
        icon.innerHTML = isAnalysis ? ICON_ANALYSIS : ICON_REPORT;
        var info = el('div', 'assistant-output-info');
        info.appendChild(el('strong', 'assistant-output-title', opts.title));
        info.appendChild(el('p', 'assistant-output-sub', opts.subtitle));
        card.append(icon, info);
        if (opts.buttonLabel && opts.onOpen) {
            var button = el('button', 'assistant-output-btn');
            button.type = 'button';
            button.appendChild(document.createTextNode(opts.buttonLabel));
            button.insertAdjacentHTML('beforeend', ICON_OPEN);
            button.addEventListener('click', opts.onOpen);
            card.appendChild(button);
        }
    }
    function renderPrivateResult(result, fresh, hydrate) {
        if (purpose() !== 'workspace') return;
        if (!result || !/^[0-9a-f-]{36}$/i.test(result.candidate || '')) return;
        if (messages().querySelector('[data-private-result="' + result.candidate + '"]')) return;
        var stick = isNearBottom();
        var card = el('section', 'assistant-source-evidence'); card.dataset.privateResult = result.candidate;
        if (result.work) card.dataset.work = result.work;
        messages().appendChild(card);
        if (result.work) {
            var metadata = byId('assistantWorkOutputs');
            if (metadata) {
                Array.from(metadata.children).forEach(function (node) { if (node.dataset.work === result.work) node.remove(); });
                metadata.hidden = !metadata.children.length;
            }
        }
        if (result.kind === 'report') {
            card.dataset.work = result.work || '';
            if (fresh) markLive(card);
            buildOutputCard(card, {
                kind: 'report',
                title: result.title || 'Report · ' + String(result.work || result.candidate).slice(0, 8),
                subtitle: result.status === 'preview_unavailable' ? 'Native report preview unavailable' : result.preparation ? 'Private report draft · Ready' : 'Private report preparation',
                buttonLabel: result.preparation ? 'Open report' : null,
                onOpen: result.preparation ? function () { if (workspaceUI) workspaceUI.openResult(result); } : null,
            });
            if (fresh && result.work && workspaceUI && workspaceUI.onReportResult) workspaceUI.onReportResult(result);
            // Opening a ready result is explicit navigation; a late result cannot steal the current view.
            if (fresh || stick) scrollDown(true, fresh ? { smooth: true } : undefined);
            return;
        }
        if (result.kind !== 'analysis') {
            if (fresh || stick) scrollDown(true, fresh ? { smooth: true } : undefined);
            return;
        }
        card.textContent = 'Loading exploratory observations…';
        var item = { result: result, card: card, session: sessionId, serial: _resultSerial, loaded: false, loading: false, eager: fresh || hydrate };
        _resultCards.push(item);
        if (fresh || hydrate) _resultReads.push(item);
        if (fresh || stick) scrollDown(true, fresh ? { smooth: true } : undefined);
        readPrivateNext();
    }
    function workOutputs(rows) {
        var stick = isNearBottom();
        var container = byId('assistantWorkOutputs');
        if (!container) { container = el('div'); container.id = 'assistantWorkOutputs'; container.setAttribute('aria-label', 'Named work in this conversation'); messages().appendChild(container); }
        container.replaceChildren();
        rows.slice(0, 25).forEach(function (row) {
            var kind = row.output_kind || row.kind || 'report';
            var transcriptCard = Array.from(messages().querySelectorAll('[data-private-result]')).find(function (card) {
                return card.dataset.work === row.id
                    || (row.candidate && card.dataset.privateResult === row.candidate)
                    || (row.preview_candidate && card.dataset.privateResult === row.preview_candidate);
            });
            if (transcriptCard) {
                if (!transcriptCard.dataset.work) transcriptCard.dataset.work = row.id;
                var title = transcriptCard.querySelector('.assistant-output-title');
                if (title) title.textContent = row.title || row.label || title.textContent;
                return;
            }
            var card = el('section', 'assistant-source-evidence'); card.dataset.work = row.id;
            var isDoc = kind === 'analysis_document';
            var isAnalysis = kind === 'analysis' || isDoc;
            var unbuiltReport = kind === 'report' && !row.candidate && !row.preparation;
            var buildingReport = unbuiltReport && (row.latest_run_state === 'accepted' || row.latest_run_state === 'running');
            var kindWord = isDoc ? 'Analysis document' : isAnalysis ? 'Analysis' : kind === 'report' ? 'Report' : 'Source work';
            var actionWord = isDoc ? 'Open analysis'
                : kind === 'analysis' ? (row.result_url === null ? 'Inspect analysis source' : 'Open analysis')
                : unbuiltReport ? 'View status'
                : kind === 'report' ? 'Open report'
                : 'Inspect work';
            var statusSuffix = row.kept_number ? ' · Kept v' + row.kept_number
                : buildingReport ? ' · Building…'
                : unbuiltReport ? (row.latest_run_state === 'failed' ? ' · Build failed' : ' · Not built')
                : ' · Draft';
            buildOutputCard(card, {
                kind: kind,
                title: row.title || row.label || kindWord + ' · ' + String(row.id).slice(0, 8),
                subtitle: kindWord + ' · v' + row.latest_number + statusSuffix,
                buttonLabel: actionWord,
                onOpen: function () { if (workspaceUI) workspaceUI.openWork(row); },
            });
            container.appendChild(card);
        });
        container.hidden = !container.children.length;
        if (stick && !container.hidden) scrollDown(true);
    }
    // One trusted table renderer serves inline answers and optional expanded analysis.
    var _ACRONYMS = Object.assign(Object.create(null), { eur: 'EUR', usd: 'USD', gbp: 'GBP', pct: '%', id: 'ID', ids: 'IDs', api: 'API', cac: 'CAC', roas: 'ROAS', arpa: 'ARPA', ltv: 'LTV', arr: 'ARR', mrr: 'MRR', p95: 'p95', p99: 'p99', ms: 'ms', sku: 'SKU', yoy: 'YoY', mom: 'MoM', qoq: 'QoQ', fy: 'FY', fx: 'FX' });
    function humanizeColumn(name) {
        var raw = String(name || '').trim();
        if (!raw || raw.indexOf(' ') >= 0) return raw;
        if (raw.indexOf('_') < 0 && raw !== raw.toUpperCase()) return raw;
        var parts = raw.toLowerCase().split('_').filter(Boolean);
        if (!parts.length) return raw;
        var unit = null;
        if (parts.length > 1 && ['eur', 'usd', 'gbp', 'ms', 'pct'].indexOf(parts[parts.length - 1]) >= 0) {
            unit = _ACRONYMS[parts.pop()];
        }
        var words = parts.map(function (w) {
            if (_ACRONYMS[w]) return _ACRONYMS[w];
            return w.charAt(0).toUpperCase() + w.slice(1);
        });
        var out = words.join(' ');
        return unit ? (unit === '%' ? out + ' (%)' : out + ' (' + unit + ')') : out;
    }
    function formatAnalysisCell(v, colName) {
        if (v === null || v === undefined) return { text: 'NULL (missing)', cls: 'is-null' };
        if (typeof v === 'number' && isFinite(v)) {
            if (v === 0) v = 0;
            if (Number.isInteger(v)) {
                var isIdCol = /(?:^|_)ids?$/i.test(String(colName || ''));
                var text = ((v >= 1900 && v <= 2100) || isIdCol) ? String(v) : v.toLocaleString();
                return { text: text, cls: 'num' };
            }
            var abs = Math.abs(v);
            var maxFrac = (abs > 0 && abs < 0.0001) ? 6 : (abs > 0 && abs < 0.01) ? 4 : 2;
            return { text: v.toLocaleString(undefined, { maximumFractionDigits: maxFrac }), cls: 'num' };
        }
        return { text: String(v), cls: '' };
    }
    function findAnalysisFindings(row, candidate) {
        var list = messages();
        if (!list) return '';
        var children = Array.from(list.children), start = -1;
        for (var i = children.length - 1; i >= 0; --i) {
            var node = children[i];
            if (node.hasAttribute && node.hasAttribute('data-private-result')) {
                if (candidate ? node.dataset.privateResult === candidate : (row && row.id && node.dataset.work === row.id)) {
                    start = i;
                    break;
                }
            }
        }
        if (start < 0) return '';
        for (var j = start + 1; j < children.length; ++j) {
            var next = children[j];
            if (next.hasAttribute && next.hasAttribute('data-private-result')) break;
            if (next.classList && next.classList.contains('assistant-msg')) {
                if (next.classList.contains('user')) break;
                if (next.classList.contains('assistant') && next.dataset.md) return next.dataset.md;
            }
        }
        return '';
    }
    function renderAnalysisContent(target, data, options) {
            var fullPage = !!(options && options.fullPage);
            var findingsMd = options && options.findingsMd ? String(options.findingsMd) : '';
            var title = (options && options.title) || data.title || 'Exploratory observations';
            if (fullPage) {
                var headWrap = el('div', 'assistant-analysis-header');
                headWrap.appendChild(el('h2', 'assistant-analysis-title', title));
                headWrap.appendChild(el('p', 'assistant-analysis-subtitle', 'Returned observations; calculation and business meaning remain unverified.'));
                target.replaceChildren(headWrap);
                if (findingsMd) {
                    var details = el('details', 'assistant-analysis-findings');
                    details.open = true;
                    var summary = el('summary');
                    summary.appendChild(el('span', '', 'Key findings'));
                    summary.appendChild(el('span', 'assistant-analysis-findings-meta', 'Assistant synthesis from conversation'));
                    var body = el('div', 'assistant-analysis-findings-body');
                    body.innerHTML = renderAssistantHtml(findingsMd);
                    details.append(summary, body);
                    target.appendChild(details);
                }
                if (data.notes && data.notes.length) {
                    var notesBox = el('div', 'assistant-analysis-notes');
                    notesBox.appendChild(el('div', 'assistant-analysis-notes-title', 'Notes & methodology'));
                    data.notes.forEach(function (note) { notesBox.appendChild(el('p', 'assistant-source-note', note)); });
                    target.appendChild(notesBox);
                }
            } else {
                target.replaceChildren(el('strong', '', title));
                target.appendChild(el('p', '', 'Returned observations; calculation and business meaning remain unverified.'));
            }
            data.tables.forEach(function (table) {
                var numericCols = table.columns.map(function (_, ci) {
                    var seen = 0, nums = 0;
                    for (var ri = 0; ri < Math.min(table.rows.length, 25); ++ri) {
                        var cell = table.rows[ri][ci];
                        if (cell !== null && cell !== undefined && cell !== '') {
                            ++seen;
                            if (typeof cell === 'number' && isFinite(cell)) ++nums;
                        }
                    }
                    return seen > 0 && nums === seen;
                });
                var wrap = el('div', 'assistant-source-table'); wrap.tabIndex = 0;
                wrap.setAttribute('role', 'region'); wrap.setAttribute('aria-label', table.label || 'Analysis table');
                var t = el('table'); t.appendChild(el('caption', '', table.label));
                var head = el('thead'), row = el('tr');
                table.columns.forEach(function (c, ci) {
                    var th = el('th', numericCols[ci] ? 'num' : '', humanizeColumn(c));
                    th.scope = 'col';
                    if (humanizeColumn(c) !== c) th.title = c;
                    row.appendChild(th);
                });
                head.appendChild(row); t.appendChild(head);
                var body = el('tbody');
                table.rows.forEach(function (cells) {
                    var tr = el('tr');
                    cells.forEach(function (v, ci) {
                        var fmt = formatAnalysisCell(v, table.columns[ci]);
                        tr.appendChild(el('td', fmt.cls, fmt.text));
                    });
                    body.appendChild(tr);
                });
                t.appendChild(body); wrap.appendChild(t);
                if (fullPage) {
                    var card = el('section', 'assistant-analysis-table-card');
                    var bar = el('div', 'assistant-analysis-table-head');
                    bar.appendChild(el('span', 'assistant-analysis-table-label', table.label || 'Observations'));
                    var rc = table.rows.length, cc = table.columns.length;
                    bar.appendChild(el('span', 'assistant-analysis-table-meta', rc + ' ' + (rc === 1 ? 'row' : 'rows') + ' · ' + cc + ' ' + (cc === 1 ? 'col' : 'cols')));
                    card.append(bar, wrap);
                    if (!rc) card.appendChild(el('p', 'assistant-source-note', 'No rows returned.'));
                    target.appendChild(card);
                } else {
                    target.appendChild(wrap);
                    if (!table.rows.length) target.appendChild(el('p', '', 'No rows returned.'));
                }
            });
            if (!fullPage) {
                (data.notes || []).forEach(function (note) { target.appendChild(el('p', 'assistant-source-note', note)); });
            }
    }
    var analysisAbort = null, analysisSerial = 0;
    function setAnalysisActions(visible) {
        var askBtn = byId('privateAnalysisAsk'), buildBtn = byId('privateAnalysisBuildReport');
        if (askBtn) askBtn.hidden = !visible;
        if (buildBtn) buildBtn.hidden = !visible;
    }
    function closeAnalysis() {
        ++analysisSerial; if (analysisAbort) analysisAbort.abort(); analysisAbort = null;
        setAnalysisActions(false);
        var content = byId('privateAnalysisContent'); if (content) content.replaceChildren();
        var pane = byId('privateAnalysisPane'); if (pane) pane.hidden = true;
        var hadAnalysis = !!(workspace && workspace.classList.contains('has-private-analysis'));
        if (workspace) workspace.classList.remove('has-private-analysis');
        if (hadAnalysis) scrollDown(true);
    }
    function openAnalysis(row) {
        closeAnalysis();
        var content = byId('privateAnalysisContent'), pane = byId('privateAnalysisPane');
        pane.hidden = false; workspace.classList.add('has-private-analysis');
        byId('chatViewTitle').textContent = row.title || row.label || 'Analysis'; content.textContent = 'Loading analysis…';
        var resultPrefix = API_BASE + '/sessions/' + sessionId + '/results/';
        var candidate = row.result_url ? row.result_url.indexOf(resultPrefix) === 0 ? row.result_url.slice(resultPrefix.length) : null : row.result_url === null ? null : row.candidate;
        if (!/^[0-9a-f-]{36}$/i.test(candidate || '')) { content.textContent = 'This work has no disclosed analysis result yet. Its source remains saved in this conversation.'; return; }
        var controller = analysisAbort = new AbortController(), serial = analysisSerial, expectedSession = sessionId;
        var timer = setTimeout(function () { controller.abort(); }, 15000);
        _fetch(API_BASE + '/sessions/' + sessionId + '/results/' + candidate, { signal: controller.signal, cache: 'no-store' }).then(function (r) {
            if (!r.ok) { var e = new Error('Analysis unavailable.'); e.status = r.status; throw e; } return r.json();
        }).then(function (data) {
            if (serial !== analysisSerial || controller.signal.aborted || sessionId !== expectedSession) return;
            renderAnalysisContent(content, data, {
                fullPage: true,
                title: row.title || row.label || data.title || 'Exploratory observations',
                findingsMd: findAnalysisFindings(row, candidate),
            });
            setAnalysisActions(!!row.latest_revision && (row.output_kind || row.kind || 'analysis') === 'analysis');
        }).catch(function (e) {
            if (serial !== analysisSerial || sessionId !== expectedSession) return;
            content.textContent = 'Analysis unavailable. Your conversation and draft are preserved.';
            if ([401, 403, 404].indexOf(e.status) >= 0) revokeVisible();
        }).finally(function () { clearTimeout(timer); if (analysisAbort === controller) analysisAbort = null; });
    }
    function readPrivateNext() {
        if (_resultAbort || _resultTimer || !_resultReads.length || !sourceVisible()) return;
        var item = _resultReads[0];
        if (!item.card.isConnected || item.loaded || (!item.eager && !privateCardVisible(item))) { _resultReads.shift(); readPrivateNext(); return; }
        var loaded = _resultCards.filter(function (other) { return other.loaded && other.card.isConnected; });
        if (loaded.length >= 4) {
            // Retain each result's place in the transcript while bounding live
            // table DOM. Scrolling back hydrates it again under current access.
            var victim = loaded.find(function (other) { return !privateCardVisible(other) && !other.card.contains(document.activeElement); });
            if (!victim) return;
            victim.card.style.minHeight = victim.card.getBoundingClientRect().height + 'px';
            victim.card.textContent = 'Loading exploratory observations…';
            victim.loaded = false;
        }
        _resultReads.shift();
        var expected = API_BASE + '/sessions/' + item.session + '/results/' + item.result.candidate;
        if (item.result.result_url !== expected) { item.card.textContent = 'Private result unavailable.'; readPrivateNext(); return; }
        item.loading = true; item.eager = false;
        var controller = _resultAbort = new AbortController();
        var timer = setTimeout(function () { controller.abort(); }, 15000);
        _fetch(expected, { signal: controller.signal, cache: 'no-store' }).then(function (r) {
            if (!r.ok) { var e = new Error('Private result unavailable.'); e.status = r.status; throw e; }
            return r.json();
        }).then(function (data) {
            if (item.serial !== _resultSerial || item.session !== sessionId || !item.card.isConnected) return;
            if (controller.signal.aborted || !sourceVisible()) { _resultReads.unshift(item); return; }
            var followBottom = isNearBottom();
            item.card.style.minHeight = '';
            renderAnalysisContent(item.card, data);
            item.loaded = true;
            if (followBottom) scrollDown(true);
        }).catch(function (e) {
            if (item.serial !== _resultSerial || item.session !== sessionId) return;
            if ([401, 403, 404].indexOf(e.status) >= 0) { revokeVisible(); sourceStatus('Private result access changed. Start a new conversation.'); }
            else if (controller.signal.aborted && !sourceVisible()) _resultReads.unshift(item);
            else { item.card.textContent = 'Reconnecting to private observations…'; _resultReads.unshift(item); }
        }).finally(function () {
            item.loading = false;
            clearTimeout(timer); if (_resultAbort === controller) _resultAbort = null;
            if (item.serial === _resultSerial && _resultReads.length && !document.hidden) {
                if (item.loaded) readPrivateNext();
                else _resultTimer = setTimeout(function () { _resultTimer = null; readPrivateNext(); }, 1500);
            }
        });
    }
    window.addEventListener('resize', readVisiblePrivateResults);
    document.addEventListener('visibilitychange', function () {
        if (document.hidden) {
            if (_resultAbort) _resultAbort.abort();
        } else readVisiblePrivateResults();
    });

    window.addEventListener('pagehide', function () { if (_resultAbort) _resultAbort.abort(); });
    window.addEventListener('pageshow', readVisiblePrivateResults);

    // ── "Ask about this chart" ─────────────────────────────────────────
    // A spark in every titled .fw-section header (portal-injected, the
    // framework markup is untouched). It opens the panel with the composer
    // addressed to that section and remembers the section as chart context
    // for the next message.
    function dataAttr(sec, name) {
        var n = sec.hasAttribute('data-' + name) ? sec : sec.querySelector('[data-' + name + ']');
        return n ? n.getAttribute('data-' + name) : null;
    }

    function mountSectionAsks(doc) {
        doc = doc || document;
        if (doc === document && !IS_REPORT) return;
        doc.querySelectorAll('.fw-section').forEach(function (sec, i) {
            var h2 = sec.querySelector(':scope > h2');
            if (!h2 || h2.querySelector('.assistant-section-ask')) return;
            var title = h2.textContent.trim();
            if (!title) return;
            var b = el('button', 'assistant-section-ask');
            b.type = 'button';
            b.innerHTML = SPARK;
            b.title = 'Ask about “' + title + '”';
            b.setAttribute('aria-label', b.title);
            b.addEventListener('click', function (ev) {
                ev.stopPropagation();  // collapsible headers toggle on click
                _chart = { section_id: sec.id || dataAttr(sec, 'section-id') || ('section-' + (i + 1)), title: title };
                var kind = dataAttr(sec, 'kind'), ds = dataAttr(sec, 'dataset-id');
                if (kind) _chart.kind = kind;
                if (ds) _chart.dataset_id = ds;
                openPanel(b);
                var t = input();
                t.value = 'About “' + title + '”: ';
                autosize();
                t.focus();
                t.setSelectionRange(t.value.length, t.value.length);
            });
            h2.appendChild(b);
        });
    }

    // ── Boot ───────────────────────────────────────────────────────────

    function boot() {
        mount();
        setPurposeLabel();
        if (!workspace) { restoreWidgetDraft(); input().addEventListener('input', saveWidgetDraft); window.addEventListener('pagehide', saveWidgetDraft); }
        ['wheel', 'touchstart', 'pointerdown'].forEach(function (evt) {
            messages().addEventListener(evt, cancelScrollDown, { passive: true });
        });
        messages().addEventListener('scroll', readVisiblePrivateResults, { passive: true });
        messages().addEventListener('toggle', function (e) {
            var d = e.target;
            if (!d || d.tagName !== 'DETAILS' || !d.open) return;
            window.requestAnimationFrame(function () {
                var box = messages();
                if (!box) return;
                var br = box.getBoundingClientRect();
                var dr = d.getBoundingClientRect();
                if (dr.bottom > br.bottom - 12) {
                    var delta = Math.min(dr.bottom - br.bottom + 20, dr.top - br.top - 12);
                    if (delta > 0) {
                        var reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                        if (typeof box.scrollBy === 'function') {
                            box.scrollBy({ top: delta, behavior: reduced ? 'auto' : 'smooth' });
                        } else {
                            box.scrollTop += delta;
                        }
                    }
                }
            });
        }, true);
        startAvailability();
        if (workspace) {
            setSessionLoading(false);
            byId('chatRepositoryCancel').textContent = byId('chatRepositorySettings').hasAttribute('href') ? 'Maybe later' : 'Close';
            byId('chatRepositoryDialog').addEventListener('keydown', function (event) {
                if (event.key === 'Escape') event.stopPropagation();
            });
            byId('chatRepositoryAction').addEventListener('click', function (event) {
                allowRepositoryAction(null, event.currentTarget);
            });
            byId('chatRepositorySettings').addEventListener('click', function () {
                byId('chatRepositoryDialog').close();
            });
            workspaceUI = window.TrellumAssistantWorkspace({
                base: API_BASE,
                load: loadSession,
                reset: function (opts) { resetSession(null, opts); },
                revoke: revokeVisible,
                stop: function () { clearSource(); stop(); },
                cancelConversation: function (sid) {
                    var key = String(sid || '');
                    if (!key) return;
                    clearBgPending(key);
                    _bgErrors.delete(key);
                    var bg = _bgStreams.get(key);
                    if (bg) {
                        _bgStreams.delete(key);
                        if (bg.reader) bg.reader.cancel().catch(function () {});
                        if (bg.abort) bg.abort.abort();
                    }
                    if (String(sessionId) === key) {
                        clearSource();
                        stop(false);
                    }
                },
                occupied: function () { return busy || decisionPending || !!activeReportSend; },
                isWorking: function (sid) {
                    var id = String(sid || '');
                    return _bgStreams.has(id) || _bgPending.has(id) || ((!!busy || !!_source) && String(sessionId) === id);
                },
                hasWorking: function () { return _bgStreams.size > 0 || _bgPending.size > 0 || !!busy || !!_source; },
                configure: function (j) { available = !!j.available; _deadline = j.deadline_s; setSessionLoading(sessionLoading); },
                sendDraft: sendDraft,
                downgradeAuthoring: downgradeWorkspace, allowRepositoryAction: allowRepositoryAction,
                unsent: function () { return _abort && _abort.unsentMessage; },
                clarification: clarificationDraft,
                restoreClarification: restoreClarification,
                draft: function (value) { if (value !== undefined) { input().value = value; autosize(); } return input().value; },
                analysis: openAnalysis, closeAnalysis: closeAnalysis, outputs: workOutputs,
                refs: function (value) {
                    if (value !== undefined) {
                        contextRefs = (Array.isArray(value) ? value : []).filter(validRef).slice(0, 8).map(function (ref) {
                            if (!ref.queuedRequest) return ref;
                            var pinned = Object.assign({}, ref, { queuedOrigin: true });
                            delete pinned.queuedRequest;
                            return pinned;
                        });
                        _chart = (contextRefs.find(function (ref) { return ref.chart; }) || {}).chart || null;
                        paintContext();
                    }
                    return contextRefs;
                },
                contextWork: workReference, cancelContext: invalidateContext,
                context: function (ref, chart) { addContext(ref); if (chart) _chart = chart; },
                refreshCaptures: function () { if (canAuthorWorkspace && sessionId) loadCaptures(sessionId); },
                focus: function () { input().focus(); },
                scrollToBottom: function () { scrollDown(true); }
            });
            return;
        }
        restoreSession();
        if (lsGet(LS_OPEN) === '1') { panel.classList.add('assistant-open'); setExpanded(true); }
    }

    function setStudioLabel(j) {
        var title = panel.querySelector('.assistant-title');
        if (title && j && j.studio_name) {
            title.textContent = (purpose() === 'report_qa' ? 'Report questions' : 'Portal assistant') + ' · ' + j.studio_name;
            panel.setAttribute('aria-label', 'AI assistant for ' + j.studio_name);
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})();
