/* Explicit native import only. Reads reconcile exact identities, never replay POST. */
(function () {
    'use strict';
    var root = document.querySelector('[data-native-regeneration]');
    if (!root) return;
    var button = root.querySelector('[data-regenerate]'), link = root.querySelector('[data-regeneration-chat]');
    var status = root.querySelector('[data-regeneration-status]'), controller, timer, disposed = false, canNew = false, failedGets = 0;
    var options = root.querySelector('.native-report-options');
    if (options) {
        var trigger = options.querySelector('summary');
        var menu = options.querySelector('.tl-console-popover');
        function dismiss() { options.open = false; }
        options.addEventListener('toggle', function () {
            if (options.open) window.TrellumConsoleShell.placeActionMenu(trigger, menu, dismiss, true);
            else window.TrellumConsoleShell.releaseActionMenu(menu);
        });
        document.addEventListener('click', function (event) {
            if (options.open && !event.composedPath().includes(options)) dismiss();
        });
        document.addEventListener('keydown', function (event) {
            if (!options.open || event.key !== 'Escape' || event.defaultPrevented) return;
            event.preventDefault();
            dismiss();
            trigger.focus({ preventScroll: true });
        });
        button.addEventListener('click', dismiss);
    }
    var key = 'trellum-native-regeneration:' + root.dataset.actor + ':' + root.dataset.url + ':' + root.dataset.receipt;
    var id; try { id = sessionStorage.getItem(key); } catch (_) {}
    function operationIdentity() {
        if (crypto.randomUUID) return crypto.randomUUID();
        var bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
        var hex = Array.from(bytes, function (value) { return value.toString(16).padStart(2, '0'); }).join('');
        return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
    }
    function stop() { clearTimeout(timer); if (controller) controller.abort(); controller = null; }
    function request(post) {
        if (!root.isConnected) { disposed = true; stop(); return; }
        if (disposed || document.hidden) return;
        stop(); controller = new AbortController(); var active = controller;
        var options = {credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: active.signal, headers: {'Accept': 'application/json', 'X-Trellum-Chat-Purpose': 'workspace'}};
        if (post) {
            options.method = 'POST'; options.headers['Content-Type'] = 'application/json';
            var csrf = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
            if (csrf) options.headers['X-CSRFToken'] = decodeURIComponent(csrf[1]);
            options.body = JSON.stringify({operation_id: id, expected_receipt: root.dataset.receipt});
        }
        var deadline = setTimeout(function () { active.abort(); }, 15000);
        fetch(root.dataset.url + (post ? '' : '/' + id), options).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (j) { if (!r.ok) { var e = new Error((j && j.error) || 'Source import unavailable.'); e.status = r.status; throw e; } return j; });
        }).then(function (j) {
            if (disposed || document.hidden || active.signal.aborted) return;
            failedGets = 0;
            canNew = ['needs_input', 'cancelled', 'refused'].indexOf(j.state) >= 0;
            button.disabled = !canNew; if (canNew) button.textContent = 'Start new source import';
            var chat = new URL(j.chat_url, location.origin);
            var editPrivate = root.hasAttribute('data-edit-private');
            if (editPrivate) chat.searchParams.set('editPrivate', '1');
            link.href = chat.pathname + chat.search;
            if (editPrivate && post) { location.assign(link.href); return; }
            link.hidden = false;
            status.textContent = j.state === 'success' ? (root.hasAttribute('data-edit-private') ? 'Source saved as a private draft. Open it in Chat to make changes.' : 'Source saved in your private Chat. Execution is unavailable by default; regeneration uses current data.')
                : ['pending', 'running'].indexOf(j.state) >= 0 ? 'Preparing repository source in your private Chat…'
                : 'Source import ' + j.state.replace(/_/g, ' ') + '. Open Chat to review source or provide input. No generation was run.';
            if (['pending', 'running'].indexOf(j.state) >= 0) timer = setTimeout(function () { request(false); }, 1000);
        }).catch(function (e) {
            if (disposed || document.hidden || controller !== active) return;
            if ((post && e.status >= 400 && e.status < 500) || (!post && (e.status === 404 || (e.status !== 403 && ++failedGets >= 5)))) {
                try { if (sessionStorage.getItem(key) === id) sessionStorage.removeItem(key); } catch (_) {}
                id = null; canNew = e.status !== 403; button.disabled = !canNew;
                button.textContent = canNew ? 'Start new source import' : (root.hasAttribute('data-edit-private') ? 'Open in Chat' : 'Regenerate');
                status.textContent = !canNew
                    ? 'Your current access does not permit regeneration.'
                    : (e.status && e.status < 500 && e.status !== 404 ? e.message : 'Source import could not be confirmed. Start a new source import when ready.');
                return;
            }
            status.textContent = e.status === 403 ? 'Your current access does not permit regeneration.' : 'Import outcome unconfirmed. Checking the same operation; no request is repeated.';
            if (e.status !== 403) timer = setTimeout(function () { request(false); }, 3000);
        }).finally(function () { clearTimeout(deadline); });
    }
    button.addEventListener('click', function () {
        if (id && !canNew) return;
        canNew = false; failedGets = 0;
        id = operationIdentity(); button.disabled = true;
        try { sessionStorage.setItem(key, id); } catch (_) {}
        status.textContent = 'Preparing repository source…'; request(true);
    });
    document.addEventListener('visibilitychange', function () { if (document.hidden) stop(); else if (id) request(false); });
    window.addEventListener('pagehide', function () { disposed = true; stop(); });
    window.addEventListener('pageshow', function (ev) { if (ev.persisted) { disposed = false; if (id) request(false); } });
    if (id) { button.disabled = true; request(false); }
})();
