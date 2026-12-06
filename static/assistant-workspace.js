/* Page navigation and metadata history; conversation rendering lives in assistant.js. */
(function () {
    'use strict';
    var S = window.TrellumAssistantShared = window.TrellumAssistantShared || {
        uuid: function () {
            if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
            return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
                var r = Math.random() * 16 | 0;
                return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
            });
        },
        csrf: function () {
            var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
            return m ? decodeURIComponent(m[1]) : '';
        },
        parseTsMs: function (v) {
            if (v == null || v === '') return 0;
            if (typeof v === 'number') return Number.isFinite(v) ? Math.floor(v < 1e12 ? v * 1000 : v) : 0;
            var n = Number(v);
            if (Number.isFinite(n) && /^\d+(?:\.\d+)?$/.test(String(v).trim())) return Math.floor(n < 1e12 ? n * 1000 : n);
            var t = Date.parse(String(v));
            return Number.isNaN(t) ? 0 : t;
        },
        escSel: function (v) {
            return window.CSS && typeof window.CSS.escape === 'function'
                ? window.CSS.escape(String(v))
                : String(v).replace(/["\\]/g, '\\$&');
        },
        el: function (tag, cls, text) {
            var n = document.createElement(tag);
            if (cls) n.className = cls;
            if (text != null) n.textContent = text;
            return n;
        },
        readJson: function (url, controller, extraHeaders) {
            var own = !controller;
            controller = controller || new AbortController();
            var timer = setTimeout(function () { controller.abort(); }, 15000);
            return fetch(url, {
                signal: controller.signal,
                credentials: 'same-origin',
                cache: 'no-store',
                headers: Object.assign({ Accept: 'application/json' }, extraHeaders || {})
            }).then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (body) {
                    if (!r.ok) {
                        var e = new Error((body && body.error) || 'Request unavailable');
                        e.status = r.status;
                        e.code = body && body.code;
                        e.body = body;
                        throw e;
                    }
                    return body;
                });
            }).finally(function () { clearTimeout(timer); });
        }
    };
    window.TrellumAssistantWorkspace = function (assistant) {
        var root = document.querySelector('[data-assistant-workspace]');
        var orgSlug = root.dataset.orgSlug || '';
        var manageUrl = orgSlug ? '/orgs/' + encodeURIComponent(orgSlug) + '/my-chats' : '';
        var status = document.getElementById('chatStatus');
        var list = document.getElementById('chatHistoryList');
        var note = document.getElementById('chatHistoryStatus');
        var search = document.getElementById('chatSearch');
        var previous = document.getElementById('chatPrevious');
        var next = document.getElementById('chatNext');
        var selected = null, selectionSerial = 0, page = 1, historySerial = 0;
        var historyAbort = null, searchTimer = null, retryTimer = null, pollTimer = null;
        var deleting = new Set();
        var draftKey = 'trellum-chat-drafts:' + root.dataset.assistantUser + ':' + location.pathname;
        var viewKey = draftKey + ':view';
        var viewParams = ['conversation', 'work', 'kept', 'preparation', 'regeneration', 'repositoryEdit', 'editPrivate'];
        var seenKey = 'trellum-chat-seen:' + root.dataset.assistantUser + ':' + location.pathname;
        var seenMap = {}, seenSeeded = false;
        try {
            var rawSeen = localStorage.getItem(seenKey);
            if (rawSeen) {
                var parsedSeen = JSON.parse(rawSeen);
                if (parsedSeen && typeof parsedSeen === 'object' && !Array.isArray(parsedSeen)) {
                    seenMap = parsedSeen;
                    seenSeeded = parsedSeen._seeded === 1;
                }
            }
        } catch (e) {}
        var latestMeta = new Map(), localUnread = new Set(), knownWorking = new Set();
        function saveSeen() {
            var keys = Object.keys(seenMap).filter(function (k) { return k !== '_seeded'; });
            if (keys.length > 200) { keys.slice(0, keys.length - 200).forEach(function (k) { delete seenMap[k]; }); }
            if (seenSeeded) seenMap._seeded = 1;
            try { localStorage.setItem(seenKey, JSON.stringify(seenMap)); } catch (e) {}
        }
        function markSeen(id, updatedAt) {
            if (!id) return;
            var sid = String(id);
            localUnread.delete(sid);
            var raw = updatedAt != null ? updatedAt : (latestMeta.get(sid) && latestMeta.get(sid).updated_at);
            var ms = S.parseTsMs(raw) || Date.now();
            if (!seenMap[sid] || ms > S.parseTsMs(seenMap[sid])) {
                seenMap[sid] = new Date(ms).toISOString();
                saveSeen();
            }
            updateRowState(sid);
        }
        function rowStatus(sid) {
            var meta = latestMeta.get(sid);
            var working = !!(meta && meta.working) || !!(assistant.isWorking && assistant.isWorking(sid));
            if (working) return 'working';
            if (String(selected) === sid) return 'seen';
            if (localUnread.has(sid)) return 'unread';
            if (meta && meta.updated_at && seenSeeded && (!seenMap[sid] || S.parseTsMs(meta.updated_at) > S.parseTsMs(seenMap[sid]))) {
                return 'unread';
            }
            return 'seen';
        }
        function updateRowState(sid) {
            var link = list.querySelector('a[data-conversation="' + S.escSel(sid) + '"]');
            if (!link || !link.parentElement) return;
            var li = link.parentElement;
            var st = rowStatus(sid);
            li.classList.toggle('is-working', st === 'working');
            li.classList.toggle('is-unread', st === 'unread');
            li.dataset.chatState = st;
            var dot = link.querySelector('.assistant-chat-status-dot');
            if (!dot) {
                dot = document.createElement('span');
                dot.className = 'assistant-chat-status-dot';
                dot.setAttribute('aria-hidden', 'true');
                link.appendChild(dot);
            }
            var dateEl = link.querySelector('.assistant-tree-caption > small');
            var meta = latestMeta.get(sid);
            if (dateEl) {
                if (st === 'working') dateEl.textContent = 'Working…';
                else if (st === 'unread') dateEl.textContent = 'New reply';
                else if (meta && meta.updated_at) dateEl.textContent = new Date(S.parseTsMs(meta.updated_at) || meta.updated_at).toLocaleDateString();
            }
            if (st === 'working') link.setAttribute('aria-label', (meta && meta.title ? meta.title : 'Conversation') + ' — working');
            else if (st === 'unread') link.setAttribute('aria-label', (meta && meta.title ? meta.title : 'Conversation') + ' — new reply');
            else link.removeAttribute('aria-label');
        }
        function scheduleHistoryPoll() {
            clearTimeout(pollTimer); pollTimer = null;
            if (disposed || document.hidden) return;
            var anyWorking = false;
            latestMeta.forEach(function (meta, sid) {
                if ((meta.working && list.querySelector('a[data-conversation="' + S.escSel(sid) + '"]')) || (assistant.isWorking && assistant.isWorking(sid))) anyWorking = true;
            });
            if (!anyWorking && assistant.hasWorking && assistant.hasWorking()) anyWorking = true;
            if (!anyWorking) return;
            pollTimer = setTimeout(function () { pollTimer = null; refresh(false, true); }, 3000);
        }
        var savedDrafts; try { savedDrafts = JSON.parse(sessionStorage.getItem(draftKey) || '[]'); } catch (e) { savedDrafts = []; }
        var drafts = new Map((Array.isArray(savedDrafts) ? savedDrafts : []).filter(function (row) { return Array.isArray(row) && row.length === 2 && typeof row[0] === 'string' && row[1] && typeof row[1] === 'object'; }).slice(-25)), disposed = false, index = (history.state || {}).chatIndex || 0;
        var url = new URL(location.href);
        var regeneration = window.TrellumRegenerationChat(root, assistant);
        var reports = window.TrellumPrivateReports(root, assistant.base, assistant);
        root.addEventListener('trellum:private-work-denied', function () {
            ++selectionSerial; assistant.revoke(); assistant.configure({ available: false });
            status.textContent = 'Private work is unavailable with your current permissions.';
        });
        root.addEventListener('trellum:conversation-unavailable', function (ev) {
            var detail = (ev && ev.detail) || {};
            var deadId = detail.id ? String(detail.id) : (selected ? String(selected) : '');
            ++selectionSerial;
            assistant.revoke({ keepHistory: true });
            regeneration.select(null);
            if (deadId) selected = deadId;
            renderUnavailableBanner(deadId, detail.status || 403, detail.message);
            var hasRow = !!(deadId && list.querySelector('a[data-conversation="' + S.escSel(deadId) + '"]'));
            status.textContent = (detail.status === 404 && !hasRow)
                ? 'Conversation unavailable. Start a new chat.'
                : 'Conversation unavailable. Delete it or start a new chat.';
        });
        function manageDeleteUrl(id) {
            return orgSlug && id ? '/orgs/' + encodeURIComponent(orgSlug) + '/my-chats/' + encodeURIComponent(id) + '/delete' : manageUrl;
        }
        function showSystemBanner(messageText, actionsList) {
            var sys = document.getElementById('assistantSystemStatus');
            if (!sys) return null;
            var banner = document.createElement('div');
            banner.className = 'assistant-error-banner';
            var msgEl = node('span', messageText);
            banner.appendChild(msgEl);
            if (actionsList && actionsList.length) {
                var actions = document.createElement('div');
                actions.className = 'assistant-error-actions';
                actionsList.forEach(function (act) { actions.appendChild(act); });
                banner.appendChild(actions);
            }
            sys.hidden = false;
            sys.replaceChildren(banner);
            return banner;
        }
        function makeActionButton(label, primary) {
            var b = node('button', label);
            b.type = 'button';
            b.className = 'assistant-error-btn' + (primary ? '' : ' assistant-error-btn-secondary');
            return b;
        }
        function makeActionLink(label, href, primary) {
            var a = node('a', label);
            a.href = href;
            a.className = 'assistant-error-btn' + (primary ? '' : ' assistant-error-btn-secondary');
            a.setAttribute('data-console-nav', '');
            return a;
        }
        function renderUnavailableBanner(id, statusCode, rawMessage) {
            var baseMsg = statusCode === 404
                ? 'This conversation is unavailable or no longer exists.'
                : 'This conversation is unavailable with your current permissions.';
            var msg = rawMessage
                ? (/unavailable/i.test(rawMessage) ? rawMessage : baseMsg + ' ' + rawMessage)
                : baseMsg;
            var actions = [];
            var hasRow = !!(id && list.querySelector('a[data-conversation="' + S.escSel(id) + '"]'));
            if (id && (statusCode !== 404 || hasRow)) {
                var delBtn = makeActionButton(statusCode === 404 ? 'Remove conversation' : 'Delete conversation', true);
                delBtn.dataset.chatDeleteBanner = id;
                delBtn.addEventListener('click', function () { deleteConversation(id, delBtn); });
                actions.push(delBtn);
            }
            var newBtn = makeActionButton('Start new chat', false);
            newBtn.dataset.chatNewBanner = '1';
            newBtn.addEventListener('click', function () { select(null, { focus: true }); });
            actions.push(newBtn);
            if (manageUrl) actions.push(makeActionLink('Manage my chats', manageUrl, false));
            showSystemBanner(msg, actions);
        }
        function renderKeptWorkBanner(id, rawMessage) {
            var msg = rawMessage || 'Kept work protects this conversation from quick deletion.';
            var actions = [];
            var reviewHref = manageDeleteUrl(id);
            if (reviewHref) actions.push(makeActionLink('Review deletion', reviewHref, true));
            if (manageUrl && manageUrl !== reviewHref) actions.push(makeActionLink('Manage my chats', manageUrl, false));
            var startNew = makeActionButton('Start new chat', false);
            startNew.dataset.chatNewBanner = '1';
            startNew.addEventListener('click', function () { select(null, { focus: true }); });
            actions.push(startNew);
            showSystemBanner(msg, actions);
            if (note) {
                note.textContent = '';
                note.appendChild(document.createTextNode('Kept work blocks quick deletion — '));
                if (reviewHref) {
                    var link = node('a', 'Review deletion');
                    link.href = reviewHref;
                    link.setAttribute('data-console-nav', '');
                    note.appendChild(link);
                }
            }
        }
        function deleteConversation(id, triggerBtn) {
            var sid = String(id || '');
            if (!sid || disposed || deleting.has(sid)) return;
            deleting.add(sid);
            if (triggerBtn) triggerBtn.disabled = true;
            var escSid = S.escSel(sid);
            var rowDel = list.querySelector('.assistant-chat-delete[data-chat-delete="' + escSid + '"]');
            if (rowDel) rowDel.disabled = true;
            var controller = new AbortController();
            var timer = setTimeout(function () { controller.abort(); }, 15000);
            var headers = {
                'X-Trellum-Chat-Actor': root.dataset.assistantUser,
                'X-Trellum-Chat-Purpose': 'workspace',
                'Accept': 'application/json'
            };
            var token = S.csrf();
            if (token) headers['X-CSRFToken'] = token;
            fetch(assistant.base + '/sessions/' + encodeURIComponent(sid), {
                method: 'DELETE',
                credentials: 'same-origin',
                cache: 'no-store',
                redirect: 'error',
                signal: controller.signal,
                headers: headers
            }).then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (body) {
                    return { ok: r.ok, status: r.status, body: body || {} };
                });
            }).then(function (res) {
                if (disposed) return;
                if (res.status === 401 || res.body.code === 'identity_changed') {
                    clearPrivateState();
                    showSystemBanner(res.body.error || 'Your session has changed. Sign in again to continue.', []);
                    return;
                }
                if (res.ok || res.status === 404) {
                    if (assistant.cancelConversation) assistant.cancelConversation(sid);
                    drafts.delete(sid);
                    try { sessionStorage.setItem(draftKey, JSON.stringify(Array.from(drafts))); } catch (err) {}
                    latestMeta.delete(sid);
                    localUnread.delete(sid);
                    knownWorking.delete(sid);
                    delete seenMap[sid];
                    saveSeen();
                    var link = list.querySelector('a[data-conversation="' + escSid + '"]');
                    var li = link && link.parentElement;
                    var tree = document.getElementById('chatSelectedTree');
                    if (li) {
                        if (tree && li.contains(tree)) list.before(tree);
                        li.remove();
                    }
                    if (String(selected) === sid) {
                        select(null, { replace: true, focus: true });
                    }
                    var remaining = list.querySelectorAll('a[data-conversation]').length;
                    note.textContent = remaining ? 'Conversation deleted.' : (search.value ? 'No matching conversations.' : 'No conversations yet.');
                    refresh(false, true);
                    return;
                }
                if (res.status === 409 && res.body.code === 'kept_work') {
                    renderKeptWorkBanner(sid, res.body.error);
                    return;
                }
                var errMsg = res.body.error || 'Deletion could not be confirmed. Your conversation is still saved.';
                if (String(selected) === sid && document.getElementById('assistantInput') && document.getElementById('assistantInput').disabled) {
                    renderUnavailableBanner(sid, 403, errMsg);
                } else {
                    var retryActions = [];
                    if (manageUrl) retryActions.push(makeActionLink('Manage my chats', manageUrl, false));
                    showSystemBanner(errMsg, retryActions);
                }
                if (note) note.textContent = errMsg;
            }).catch(function () {
                if (disposed) return;
                var errMsg = 'Deletion could not be confirmed. Your conversation is still saved.';
                if (String(selected) === sid && document.getElementById('assistantInput') && document.getElementById('assistantInput').disabled) {
                    renderUnavailableBanner(sid, 403, errMsg);
                } else {
                    var retryActions = [];
                    if (manageUrl) retryActions.push(makeActionLink('Manage my chats', manageUrl, false));
                    showSystemBanner(errMsg, retryActions);
                }
                if (note) note.textContent = errMsg;
            }).finally(function () {
                clearTimeout(timer);
                deleting.delete(sid);
                if (triggerBtn && triggerBtn.isConnected) triggerBtn.disabled = false;
                var liveRowDel = list.querySelector('.assistant-chat-delete[data-chat-delete="' + escSid + '"]');
                if (liveRowDel) liveRowDel.disabled = false;
            });
        }
        function node(tag, text) { var n = document.createElement(tag); n.textContent = text; return n; }
        function pointer() { return new URL(location.href).searchParams.get('conversation'); }
        function rememberDraft(fallbackText) {
            if (draftRevalidating) return;
            drafts.delete(selected || ''); drafts.set(selected || '', {
                text: (assistant.draft() || (typeof fallbackText === 'string' ? fallbackText : '')).slice(0, 16000),
                refs: assistant.refs(), clarification: assistant.clarification()
            });
            while (drafts.size > 25) drafts.delete(drafts.keys().next().value);
            try { sessionStorage.setItem(draftKey, JSON.stringify(Array.from(drafts))); } catch (e) {}
        }
        document.getElementById('assistantInput').addEventListener('input', rememberDraft);
        function clearDrafts() { drafts.clear(); assistant.draft(''); assistant.refs([]); try { sessionStorage.removeItem(draftKey); } catch (e) {} }
        function clearPrivateState() {
            clearDrafts();
            try { sessionStorage.removeItem(viewKey); } catch (e) {}
            list.before(document.getElementById('chatSelectedTree')); list.replaceChildren(); reports.select(null); regeneration.select(null);
        }
        function rememberView() {
            var params = new URLSearchParams(location.search), saved = new URLSearchParams();
            if (params.get('conversation')) viewParams.forEach(function (name) { if (params.has(name)) saved.set(name, params.get(name)); });
            try { sessionStorage.setItem(viewKey, saved.toString()); } catch (e) {}
        }
        function writeURL(id, replace) {
            url = new URL(location.href);
            if (id !== pointer()) viewParams.slice(1).forEach(function (name) { url.searchParams.delete(name); });
            if (id) url.searchParams.set('conversation', id); else url.searchParams.delete('conversation');
            if (!replace) ++index;
            history[replace ? 'replaceState' : 'pushState'](Object.assign({}, history.state, { chatIndex: index }), '', url);
            rememberView();
        }
        if (!url.search) {
            try {
                var previousView = new URLSearchParams(sessionStorage.getItem(viewKey) || '');
                viewParams.forEach(function (name) { if (previousView.has(name)) url.searchParams.set(name, previousView.get(name)); });
                if (url.search) history.replaceState(history.state, '', url);
            } catch (e) {}
        }
        writeURL(pointer(), true);
        root.addEventListener('trellum:chat-view', function () { index = (history.state || {}).chatIndex || 0; rememberView(); });
        // Reads have a deadline covering the response body as well as headers.
        function read(path, controller) {
            return S.readJson(path, controller, {
                'X-Trellum-Chat-Actor': root.dataset.assistantUser,
                'X-Trellum-Chat-Purpose': 'workspace'
            });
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
                if (reports.syncTreeVisibility) reports.syncTreeVisibility();
            } else {
                var body = document.querySelector('.assistant-workspace-history-body');
                if (body && tree.parentElement !== body) body.insertBefore(tree, list);
                if (tree) tree.hidden = true;
            }
        }
        function refresh(retry, silent) {
            clearTimeout(retryTimer);
            if (disposed) return;
            if (historyAbort) historyAbort.abort();
            var controller = historyAbort = new AbortController(), serial = ++historySerial;
            if (!silent) note.textContent = 'Loading conversations…';
            previous.disabled = next.disabled = true;
            var params = new URLSearchParams({ page: page, q: search.value, purpose: 'workspace' });
            read(assistant.base + '/history?' + params, controller).then(function (j) {
                if (disposed || serial !== historySerial || controller.signal.aborted) return;
                if (draftRevalidating && !selected) {
                    draftRevalidating = false;
                    var draft = drafts.get('') || {};
                    if (!assistant.draft()) assistant.draft(draft.text || '');
                    if (!assistant.refs().length) assistant.refs(draft.refs || []);
                    rememberDraft();
                }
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
                if (!search.value && j.page === 1) {
                    Array.from(latestMeta.keys()).forEach(function (id) { if (!nextIds.has(id)) latestMeta.delete(id); });
                }
                page = j.page;
                var firstLoadSeed = !seenSeeded;
                var cursor = list.firstElementChild;
                j.sessions.forEach(function (s) {
                    var id = String(s.id);
                    var wasWorking = knownWorking.has(id);
                    var clientWorking = !!(assistant.isWorking && assistant.isWorking(id));
                    var isWorkingNow = !!s.working || clientWorking;
                    if (isWorkingNow) knownWorking.add(id); else knownWorking.delete(id);
                    latestMeta.set(id, { title: s.title || 'Untitled', updated_at: s.updated_at, working: !!s.working });
                    if (firstLoadSeed && !isWorkingNow && s.updated_at) {
                        var seedMs = S.parseTsMs(s.updated_at);
                        if (seedMs) seenMap[id] = new Date(seedMs).toISOString();
                    } else if (String(selected) === id && !isWorkingNow && s.updated_at) {
                        var curMs = S.parseTsMs(s.updated_at);
                        if (curMs) seenMap[id] = new Date(curMs).toISOString();
                        localUnread.delete(id);
                    } else if (wasWorking && !isWorkingNow && String(selected) !== id) {
                        localUnread.add(id);
                    }
                    var target = new URL(location.href);
                    if (id !== String(pointer() || '')) {
                        viewParams.slice(1).forEach(function (name) { target.searchParams.delete(name); });
                    }
                    target.searchParams.set('conversation', s.id);
                    var href = target.pathname + target.search;
                    var titleText = s.title || 'Untitled';
                    var dateText = new Date(S.parseTsMs(s.updated_at) || s.updated_at).toLocaleDateString();
                    var li = existing.get(id);
                    if (li) {
                        var a = li.querySelector('a[data-conversation]');
                        if (a.getAttribute('href') !== href) a.href = href;
                        var titleEl = a.querySelector('.assistant-tree-caption > span');
                        var dateEl = a.querySelector('.assistant-tree-caption > small');
                        if (titleEl && titleEl.textContent !== titleText) titleEl.textContent = titleText;
                        if (dateEl && dateEl.textContent !== dateText) dateEl.textContent = dateText;
                        var delExisting = li.querySelector('.assistant-chat-delete');
                        if (delExisting) delExisting.setAttribute('aria-label', 'Delete conversation: ' + titleText);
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
                        var del = node('button', '');
                        del.type = 'button';
                        del.className = 'assistant-chat-delete';
                        del.dataset.chatDelete = id;
                        del.setAttribute('aria-label', 'Delete conversation: ' + titleText);
                        del.title = 'Delete conversation';
                        var delTpl = document.getElementById('chatTreeIcon-delete');
                        if (delTpl && delTpl.content && delTpl.content.firstElementChild) {
                            del.appendChild(delTpl.content.firstElementChild.cloneNode(true));
                        } else {
                            del.textContent = '×';
                        }
                        del.addEventListener('click', function (ev) {
                            ev.preventDefault();
                            ev.stopPropagation();
                            deleteConversation(id, del);
                        });
                        li.appendChild(del);
                    }
                    if (li !== cursor) list.insertBefore(li, cursor);
                    cursor = li.nextElementSibling;
                    updateRowState(id);
                });
                if (firstLoadSeed) { seenSeeded = true; saveSeen(); list.querySelectorAll('a[data-conversation]').forEach(function (a) { updateRowState(a.dataset.conversation); }); }
                markSelected();
                scheduleHistoryPoll();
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
            if (!options.pop && !options.initial && !options.revalidate && selected && String(selected) === String(id)) {
                if (reports.showConversation) reports.showConversation();
                if (options.focus) { var close = document.querySelector('[data-console-shell].is-open [data-console-close]'); if (close) close.click(); assistant.focus(); }
                return true;
            }
            if (!options.initial || options.revalidate) rememberDraft();
            draftRevalidating = !!options.revalidateDraft;
            if (selected !== id) reports.select(null);
            selected = id; regeneration.select(null);
            var serial = ++selectionSerial;
            if (!options.pop) writeURL(id, !!options.replace);
            markSelected();
            if (options.focus) { var close = document.querySelector('[data-console-shell].is-open [data-console-close]'); if (close) close.click(); }
            var draft = drafts.get(id || '') || {};
            if (!options.revalidateDraft) { assistant.draft(draft.text || ''); assistant.refs(draft.refs || []); }
            if (!id) {
                assistant.reset({ keepRunning: true }); reports.select(null); document.getElementById('chatViewTitle').textContent = 'Conversation'; status.textContent = ''; if (options.focus) assistant.focus(); return true;
            }
            if (!options.silent) status.textContent = 'Loading conversation…';
            markSeen(id);
            assistant.load(id, { preserveScroll: options.preserveScroll, silent: options.silent, refsKnown: Object.prototype.hasOwnProperty.call(draft, 'refs') }).then(function (s) {
                if (disposed || serial !== selectionSerial || !s) return;
                draftRevalidating = false;
                if (options.revalidateDraft) { assistant.draft(draft.text || ''); if (draft.refs) assistant.refs(draft.refs); }
                assistant.restoreClarification(draft.clarification);
                status.textContent = '';
                if (!s.in_flight && !s.source_pending && !s.private_run_pending && !(assistant.isWorking && assistant.isWorking(id)) && s.updated_at) {
                    var iso = typeof s.updated_at === 'number' ? new Date(s.updated_at * 1000).toISOString() : String(s.updated_at);
                    markSeen(id, iso);
                } else {
                    updateRowState(String(id));
                    scheduleHistoryPoll();
                }
                reports.select(id);
                reports.setWorking(!!(s.in_flight || s.source_pending || s.private_run_pending || (assistant.isWorking && assistant.isWorking(id))));
                regeneration.select(id);
                if (options.revalidate) reports.restore({ revalidate: true });
                if (options.focus) assistant.focus();
            }).catch(function (e) {
                if (disposed || serial !== selectionSerial) return;
                draftRevalidating = false;
                if (e.isAuth || e.status === 401 || e.code === 'identity_changed') clearPrivateState();
                else if (e.status === 403 || e.status === 404) {
                    drafts.delete(id || ''); assistant.draft(''); assistant.refs([]);
                    try { sessionStorage.setItem(draftKey, JSON.stringify(Array.from(drafts))); } catch (err) {}
                    renderUnavailableBanner(id, e.status, e.message);
                }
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
            var targetIndex = (history.state || {}).chatIndex || 0;
            select(pointer(), { pop: true });
            index = targetIndex;
            rememberView();
        });
        var draftRevalidating = false;
        window.addEventListener('pagehide', function () {
            rememberDraft(assistant.unsent());
            disposed = true; ++historySerial; ++selectionSerial;
            clearTimeout(searchTimer); clearTimeout(retryTimer); clearTimeout(pollTimer);
            if (historyAbort) historyAbort.abort();
            // Stored drafts contain no transcripts or report payloads.
            assistant.reset();
            assistant.draft(''); assistant.refs([]);
        });
        window.addEventListener('pageshow', function (ev) {
            if (!ev.persisted) return;
            disposed = false; select(pointer(), { pop: true, initial: true, revalidateDraft: true }); refresh();
        });
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) {
                ++historySerial; if (historyAbort) historyAbort.abort(); clearTimeout(retryTimer); clearTimeout(pollTimer);
            } else if (!disposed) {
                refresh(false, true);
                if (selected && !assistant.occupied()) select(selected, { pop: true, initial: true, preserveScroll: true, revalidate: true, silent: true });
            }
        });
        select(pointer(), { pop: true, initial: true }); refresh();
        return {
            created: function (s) { drafts.delete(''); selected = String(s.id); markSeen(selected); rememberDraft(); reports.select(selected); writeURL(selected, true); markSelected(); refresh(false, true); },
            restoreNewDraft: function (text) {
                if (!text) return;
                var cur = drafts.get('') || { text: '', refs: [] };
                if (!cur.text) {
                    drafts.set('', { text: String(text).slice(0, 16000), refs: cur.refs || [] });
                    try { sessionStorage.setItem(draftKey, JSON.stringify(Array.from(drafts))); } catch (e) {}
                    if (!selected && !assistant.draft()) assistant.draft(drafts.get('').text);
                }
            },
            reportContext: reports.reportContext,
            openResult: function (result) { reports.openResult(result); },
            onReportResult: function (result) { reports.onReportResult(result); },
            openWork: function (row) { reports.openWork(row); },
            clearPrivateState: clearPrivateState,
            onTurnStart: function (sid) {
                if (!sid) return;
                var id = String(sid);
                knownWorking.add(id);
                var prev = latestMeta.get(id) || { title: 'Conversation', updated_at: new Date().toISOString() };
                latestMeta.set(id, Object.assign({}, prev, { working: true }));
                updateRowState(id);
                if (String(selected) === id) reports.setWorking(true);
                scheduleHistoryPoll();
            },
            onTurnEnd: function (sid, opts) {
                if (!sid) return;
                var id = String(sid);
                var nowIso = new Date().toISOString();
                var prev = latestMeta.get(id) || { title: 'Conversation', updated_at: nowIso };
                if (opts && opts.waiting) {
                    knownWorking.add(id);
                    latestMeta.set(id, Object.assign({}, prev, { working: true, updated_at: nowIso }));
                    updateRowState(id);
                    if (String(selected) === id) {
                        reports.setWorking(true);
                        if (opts.reload) select(id, { pop: true, initial: true, preserveScroll: true, silent: true });
                        if (assistant.refreshCaptures) assistant.refreshCaptures();
                    }
                    if (!(opts && opts.deferRefresh)) { refresh(false, true); reports.refresh(); }
                    scheduleHistoryPoll();
                    return;
                }
                knownWorking.delete(id);
                latestMeta.set(id, Object.assign({}, prev, { working: false, updated_at: nowIso }));
                if (String(selected) === id) {
                    reports.setWorking(false);
                    markSeen(id, nowIso);
                    if (opts && opts.reload) select(id, { pop: true, initial: true, preserveScroll: true, silent: true });
                    if (assistant.refreshCaptures) assistant.refreshCaptures();
                } else if (!(opts && (opts.cancelled || opts.error))) {
                    localUnread.add(id);
                    updateRowState(id);
                } else {
                    updateRowState(id);
                }
                if (!(opts && opts.deferRefresh)) { refresh(false, true); reports.refresh(); }
            },
            refresh: function () { page = 1; refresh(false, true); reports.refresh(); }
        };
    };
})();
