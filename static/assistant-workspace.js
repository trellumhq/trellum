/* Page navigation and metadata history; conversation rendering lives in assistant.js. */
(function () {
    'use strict';
    window.TrellumAssistantWorkspace = function (assistant) {
        var root = document.querySelector('[data-assistant-workspace]');
        var status = document.getElementById('chatStatus');
        var list = document.getElementById('chatHistoryList');
        var note = document.getElementById('chatHistoryStatus');
        var search = document.getElementById('chatSearch');
        var previous = document.getElementById('chatPrevious');
        var next = document.getElementById('chatNext');
        var selected = null, selectionSerial = 0, page = 1, historySerial = 0;
        var historyAbort = null, searchTimer = null, retryTimer = null;
        var draftKey = 'trellum-chat-drafts:' + root.dataset.assistantUser + ':' + location.pathname;
        var savedDrafts; try { savedDrafts = JSON.parse(sessionStorage.getItem(draftKey) || '[]'); } catch (e) { savedDrafts = []; }
        var drafts = new Map((Array.isArray(savedDrafts) ? savedDrafts : []).filter(function (row) { return Array.isArray(row) && row.length === 2 && typeof row[0] === 'string' && row[1] && typeof row[1] === 'object'; }).slice(-25)), disposed = false, index = (history.state || {}).chatIndex || 0;
        var url = new URL(location.href), ignoringPop = false;
        var regeneration = window.TrellumRegenerationChat(root, assistant);
        var reports = window.TrellumPrivateReports(root, assistant.base, assistant);
        root.addEventListener('trellum:private-work-denied', function () {
            ++selectionSerial; assistant.revoke(); assistant.configure({ available: false });
            status.textContent = 'Private work is unavailable with your current permissions.';
        });
        function node(tag, text) { var n = document.createElement(tag); n.textContent = text; return n; }
        function pointer() { return new URL(location.href).searchParams.get('conversation'); }
        function rememberDraft() {
            drafts.delete(selected || ''); drafts.set(selected || '', { text: assistant.draft().slice(0, 16000), refs: assistant.refs() });
            while (drafts.size > 25) drafts.delete(drafts.keys().next().value);
            try { sessionStorage.setItem(draftKey, JSON.stringify(Array.from(drafts))); } catch (e) {}
        }
        document.getElementById('assistantInput').addEventListener('input', rememberDraft);
        function clearDrafts() { drafts.clear(); assistant.draft(''); assistant.refs([]); try { sessionStorage.removeItem(draftKey); } catch (e) {} }
        function clearPrivateState() { clearDrafts(); list.before(document.getElementById('chatSelectedTree')); list.replaceChildren(); reports.select(null); regeneration.select(null); }
        function writeURL(id, replace) {
            url = new URL(location.href);
            if (id !== pointer()) { url.searchParams.delete('work'); url.searchParams.delete('kept'); url.searchParams.delete('regeneration'); }
            if (id) url.searchParams.set('conversation', id); else url.searchParams.delete('conversation');
            if (!replace) ++index;
            history[replace ? 'replaceState' : 'pushState'](Object.assign({}, history.state, { chatIndex: index }), '', url);
        }
        writeURL(pointer(), true);
        root.addEventListener('trellum:chat-view', function () { index = (history.state || {}).chatIndex || 0; });
        // Reads have a deadline covering the response body as well as headers.
        function read(path, controller) {
            var timer = setTimeout(function () { controller.abort(); }, 15000);
            return fetch(path, { signal: controller.signal, credentials: 'same-origin', cache: 'no-store',
                headers: { 'X-Trellum-Chat-Actor': root.dataset.assistantUser, 'X-Trellum-Chat-Purpose': 'workspace' } })
                .then(function (r) {
                    if (!r.ok) { var e = new Error('Read unavailable'); e.status = r.status; throw e; }
                    return r.json();
                }).finally(function () { clearTimeout(timer); });
        }
        function markSelected() {
            var tree = document.getElementById('chatSelectedTree');
            var activeLi = null;
            list.querySelectorAll('a[data-conversation]').forEach(function (a) {
                var active = a.dataset.conversation === String(selected);
                if (active) {
                    a.setAttribute('aria-current', 'true');
                    activeLi = a.parentElement;
                } else {
                    a.removeAttribute('aria-current');
                }
            });
            if (activeLi) {
                if (tree.parentElement !== activeLi) activeLi.appendChild(tree);
            } else {
                var body = document.querySelector('.assistant-workspace-history-body');
                if (body && tree.parentElement !== body) body.insertBefore(tree, list);
            }
        }
        function refresh(retry) {
            clearTimeout(retryTimer);
            if (disposed) return;
            if (historyAbort) historyAbort.abort();
            var controller = historyAbort = new AbortController(), serial = ++historySerial;
            note.textContent = 'Loading conversations…';
            previous.disabled = next.disabled = true;
            var params = new URLSearchParams({ page: page, q: search.value, purpose: 'workspace' });
            read(assistant.base + '/history?' + params, controller).then(function (j) {
                if (disposed || serial !== historySerial || controller.signal.aborted) return;
                var tree = document.getElementById('chatSelectedTree');
                var existing = new Map();
                Array.from(list.children).forEach(function (item) {
                    var link = item.querySelector('a[data-conversation]');
                    if (link) existing.set(link.dataset.conversation, item);
                });
                var nextIds = new Set(j.sessions.map(function (s) { return String(s.id); }));
                existing.forEach(function (item, id) {
                    if (!nextIds.has(id)) {
                        if (item.contains(tree)) list.before(tree);
                        item.remove();
                    }
                });
                page = j.page;
                var cursor = list.firstElementChild;
                j.sessions.forEach(function (s) {
                    var id = String(s.id);
                    var target = new URL(location.href);
                    if (id !== pointer()) target.searchParams.delete('regeneration');
                    target.searchParams.set('conversation', s.id);
                    var href = target.pathname + target.search;
                    var titleText = s.title || 'Untitled';
                    var dateText = new Date(s.updated_at).toLocaleDateString();
                    var li = existing.get(id);
                    if (li) {
                        var a = li.querySelector('a[data-conversation]');
                        if (a.getAttribute('href') !== href) a.href = href;
                        var titleEl = a.querySelector('.assistant-tree-caption > span');
                        var dateEl = a.querySelector('.assistant-tree-caption > small');
                        if (titleEl && titleEl.textContent !== titleText) titleEl.textContent = titleText;
                        if (dateEl && dateEl.textContent !== dateText) dateEl.textContent = dateText;
                    } else {
                        li = node('li', '');
                        var a = node('a', '');
                        a.href = href;
                        a.dataset.conversation = id;
                        a.appendChild(document.getElementById('chatTreeIcon-conversation').content.firstElementChild.cloneNode(true));
                        var caption = node('span', ''); caption.className = 'assistant-tree-caption';
                        caption.append(node('span', titleText), node('small', dateText));
                        a.appendChild(caption);
                        a.addEventListener('click', function (ev) {
                            if (ev.button || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
                            ev.preventDefault(); select(id, { focus: true });
                        });
                        li.appendChild(a);
                    }
                    if (li !== cursor) list.insertBefore(li, cursor);
                    cursor = li.nextElementSibling;
                });
                markSelected();
                note.textContent = j.sessions.length ? '' : search.value ? 'No matching conversations.' : 'No conversations yet.';
                document.getElementById('chatPage').textContent = j.num_pages > 1 ? page + ' / ' + j.num_pages : '';
                previous.disabled = !j.has_previous; next.disabled = !j.has_next;
            }).catch(function (e) {
                if (disposed || serial !== historySerial) return;
                if (e.status === 401 || e.status === 403 || e.status === 404) {
                    list.before(document.getElementById('chatSelectedTree')); list.replaceChildren();
                    ++selectionSerial; assistant.revoke(); assistant.configure({ available: false });
                    status.textContent = 'Chat is unavailable with your current permissions.';
                    note.textContent = 'Private history is unavailable.';
                } else if (!retry && !document.hidden) {
                    note.textContent = 'Reconnecting to conversation history…';
                    retryTimer = setTimeout(function () { refresh(true); }, 1500);
                } else note.textContent = 'Conversation history could not be loaded.';
            }).finally(function () { if (historyAbort === controller) historyAbort = null; });
        }
        function select(id, options) {
            options = options || {};
            if (options.pop && !options.initial && selected === id) { reports.restore(); return true; }
            if (!options.initial || options.revalidate) rememberDraft();
            if (selected !== id) reports.select(null);
            selected = id; regeneration.select(null);
            var serial = ++selectionSerial;
            if (!options.pop) writeURL(id, !!options.replace);
            markSelected();
            if (options.focus) { var close = document.querySelector('[data-console-shell].is-open [data-console-close]'); if (close) close.click(); }
            var draft = drafts.get(id || '') || {};
            assistant.draft(draft.text || ''); assistant.refs(draft.refs || []);
            if (!id) {
                assistant.reset(); reports.select(null); document.getElementById('chatViewTitle').textContent = 'Conversation'; status.textContent = ''; if (options.focus) assistant.focus(); return true;
            }
            if (!options.silent) status.textContent = 'Loading conversation…';
            assistant.load(id, { preserveScroll: options.preserveScroll, silent: options.silent, refsKnown: Object.prototype.hasOwnProperty.call(draft, 'refs') }).then(function (s) {
                if (disposed || serial !== selectionSerial || !s) return;
                status.textContent = '';
                reports.select(id); regeneration.select(id);
                if (options.revalidate) reports.restore({ revalidate: true });
                if (options.focus) assistant.focus();
            }).catch(function (e) {
                if (disposed || serial !== selectionSerial) return;
                if (e.isAuth || e.status === 401 || e.code === 'identity_changed') clearPrivateState();
                else if (e.status === 403 || e.status === 404) { drafts.delete(id || ''); assistant.draft(''); }
                status.textContent = 'Conversation unavailable. Choose another conversation or start a new chat.';
            });
            return true;
        }
        document.getElementById('chatNew').addEventListener('click', function () { select(null, { focus: true }); });
        previous.addEventListener('click', function () { --page; refresh(); });
        next.addEventListener('click', function () { ++page; refresh(); });
        search.addEventListener('input', function () {
            clearTimeout(searchTimer);
            // Fence an old search immediately, including during the debounce.
            ++historySerial; if (historyAbort) historyAbort.abort();
            searchTimer = setTimeout(function () { page = 1; refresh(); }, 400);
        });
        window.addEventListener('popstate', function () {
            if (ignoringPop) { ignoringPop = false; return; }
            var targetIndex = (history.state || {}).chatIndex || 0;
            if (!select(pointer(), { pop: true })) {
                ignoringPop = true; history.go(index - targetIndex); return;
            }
            index = targetIndex;
        });
        window.addEventListener('beforeunload', function (ev) {
            if (assistant.occupied() || assistant.draft().trim()) { ev.preventDefault(); ev.returnValue = ''; }
        });
        window.addEventListener('pagehide', function () {
            rememberDraft();
            disposed = true; ++historySerial; ++selectionSerial;
            clearTimeout(searchTimer); clearTimeout(retryTimer);
            if (historyAbort) historyAbort.abort();
            // Stored drafts contain no transcripts or report payloads.
            assistant.reset();
        });
        window.addEventListener('pageshow', function (ev) {
            if (!ev.persisted) return;
            disposed = false; select(pointer(), { pop: true, initial: true }); refresh();
        });
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) {
                ++historySerial; if (historyAbort) historyAbort.abort(); clearTimeout(retryTimer);
            } else if (!disposed) {
                refresh();
                if (selected && !assistant.occupied()) select(selected, { pop: true, initial: true, preserveScroll: true, revalidate: true, silent: true });
            }
        });
        select(pointer(), { pop: true, initial: true }); refresh();
        return {
            created: function (s) { drafts.delete(''); selected = String(s.id); rememberDraft(); reports.select(selected); writeURL(selected, true); markSelected(); refresh(); },
            openResult: function (result) { reports.openResult(result); },
            openWork: function (row) { reports.openWork(row); },
            clearPrivateState: clearPrivateState,
            refresh: function () { page = 1; refresh(); reports.refresh(); }
        };
    };
})();
