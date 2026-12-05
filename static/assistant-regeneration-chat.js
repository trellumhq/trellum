/* Owned import state in Chat. No automatic generation or draft submission. */
(function () {
    'use strict';
    window.TrellumRegenerationChat = function (root, assistant) {
        var panel = document.createElement('section'); panel.className = 'ui-form-section'; panel.setAttribute('data-regeneration-chat-notice', ''); panel.hidden = true;
        var status = document.createElement('p'), use = document.createElement('button'), cancel = document.createElement('button');
        status.setAttribute('role', 'status');
        use.type = cancel.type = 'button'; use.className = cancel.className = 'ui-btn ghost';
        use.textContent = 'Open source / Prepare prompt'; cancel.textContent = 'Cancel source import';
        panel.append(status, use, cancel); document.getElementById('assistantMessages').before(panel);
        var editing = false;
        var session, id, data, readAbort, timer, serial = 0, writing = false;
        function stop() { clearTimeout(timer); if (readAbort) readAbort.abort(); readAbort = null; }
        function path() { return assistant.base + '/sessions/' + session + '/native-imports/' + id; }
        function read() {
            if (!root.isConnected) { stop(); panel.hidden = true; return; }
            if (!id || document.hidden || panel.hidden || writing) return;
            stop(); var s = serial, controller = readAbort = new AbortController();
            var deadline = setTimeout(function () { controller.abort(); }, 15000);
            fetch(path(), {credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
                headers: {'X-Trellum-Chat-Purpose': 'workspace', 'X-Trellum-Chat-Actor': root.dataset.assistantUser}}).then(function (r) {
                return r.json().then(function (j) { if (!r.ok) { var e = new Error(j.error || 'Import unavailable.'); e.status = r.status; throw e; } return j; });
            }).then(function (j) {
                if (s !== serial || controller.signal.aborted) return;
                data = j; use.hidden = !j.work; cancel.hidden = ['pending', 'running'].indexOf(j.state) < 0;
                status.textContent = editing && j.state === 'success' ? 'The repository source is ready. Attach the private draft and describe your changes.' : j.state === 'success' ? 'Repository source saved in your private Chat. Regeneration uses current data. Execution is unavailable by default; review source and provide missing inputs before an explicit new run.'
                    : ['pending', 'running'].indexOf(j.state) >= 0 ? 'Preparing repository source… No report generation has run.'
                    : 'Source import ' + j.state.replace(/_/g, ' ') + '. Retained source and drafts remain private. A new import requires deliberate admission from the report.';
                if (['pending', 'running'].indexOf(j.state) >= 0) timer = setTimeout(read, 1000);
            }).catch(function (e) {
                if (s !== serial || readAbort !== controller || document.hidden) return;
                use.hidden = cancel.hidden = true;
                status.textContent = e.status === 403 ? 'Source access changed. This import is unavailable.' : 'Reconnecting to source import status…';
                if (e.status !== 403) timer = setTimeout(read, 2000);
            }).finally(function () { clearTimeout(deadline); });
        }
        use.addEventListener('click', function () {
            if (!data || !data.work) return;
            // The existing owned work action rechecks lineage before restoring
            // context and appends to an unsent draft without moving Keep.
            root.dispatchEvent(new CustomEvent('trellum:regenerate-work', {detail: {id: data.work, edit: editing}}));
        });
        cancel.addEventListener('click', function () {
            if (writing) return;
            stop(); writing = true; cancel.disabled = true;
            var controller = new AbortController();
            var csrf = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
            var deadline = setTimeout(function () { controller.abort(); }, 15000);
            fetch(path() + '/cancel', {method: 'POST', credentials: 'same-origin', signal: controller.signal,
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf ? decodeURIComponent(csrf[1]) : '', 'X-Trellum-Chat-Purpose': 'workspace'}, body: '{}'})
                .finally(function () { clearTimeout(deadline); writing = false; cancel.disabled = false; read(); }).catch(function () {});
        });
        document.addEventListener('visibilitychange', function () { if (document.hidden) stop(); else read(); });
        window.addEventListener('pagehide', function () { ++serial; stop(); panel.hidden = true; });
        return {select: function (selected) {
            ++serial; stop(); data = null; session = selected;
            var url = new URL(location.href); id = url.searchParams.get('regeneration');
            editing = url.searchParams.get('editPrivate') === '1';
            use.textContent = editing ? 'Attach private draft' : 'Open source / Prepare prompt';
            if (url.searchParams.get('repositoryEdit') === '1' && String(selected) === url.searchParams.get('conversation')) {
                status.textContent = 'This chat opens with the published report attached. Use it to review the report and plan changes. Apply layout and source changes in the studio repository.';
                panel.hidden = false;
                use.hidden = cancel.hidden = true;
                return;
            }
            panel.hidden = !id || String(selected) !== url.searchParams.get('conversation');
            use.hidden = cancel.hidden = true; if (!panel.hidden) read();
        }};
    };
})();
