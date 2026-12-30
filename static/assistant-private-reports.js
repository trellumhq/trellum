/* Private full-page workspace only. Frames carry no host integration authority. */
(function () {
    'use strict';
    window.TrellumPrivateReports = function (root, base, assistant) {
        var S = window.TrellumAssistantShared;
        function byId(id) { return document.getElementById(id); }
        function node(tag, text) { return S.el(tag, '', text); }
        var list = byId('privateWorkList'), listStatus = byId('privateWorkStatus'), selectedTree = byId('chatSelectedTree');
        var detail = byId('privateWorkDetail'), visibleWork = new Map();
        var pane = byId('privateReportPane'), tabs = byId('privateReportTabs');
        var reportStatus = byId('privateReportStatus'), frame = byId('privateReportFrame');
        var generatedDate = node('p', ''); generatedDate.className = 'muted'; generatedDate.hidden = true; reportStatus.after(generatedDate);
        var keep = byId('privateReportKeep'), prepare = byId('privateReportPrepare'), cancel = byId('privateReportCancel');
        var regenerate = node('button', 'Regenerate / Open in Chat'); regenerate.type = 'button'; regenerate.className = 'ui-btn ghost'; regenerate.hidden = true;
        byId('privateReportChat').before(regenerate);
        var chatView = byId('privateChatView'), reportView = byId('privateReportView');
        var licence = byId('privateReportLicence'), source = byId('privateReportSource');
        var conversation = null, generation = 0, reportGeneration = 0, workGeneration = 0, page = 1;
        var workAbort = null, reportAbort = null, regenAbort = null, writeAbort = null, captureAbort = null, pollTimer = null, workTimer = null;
        function canAuthor() { return root.dataset.regenerationAuthor === '1'; }
        function showRepositoryActions() { return !!root.dataset.repositoryState; }
        function publicationLabel(row) {
            if (isDocWork(row)) return 'Publish analysis';
            return canAuthor() ? 'Review publication' : 'Publish report';
        }
        function allowPublication(row, trigger) {
            return assistant.allowRepositoryAction(isDocWork(row) ? 'publishAnalysis' : 'publishReport', trigger);
        }
        function prepareUnavailable() {
            return showRepositoryActions()
                ? 'Connect and initialize a studio repository to prepare a new preview.'
                : 'Preparing a preview requires developer access.';
        }
        var open = new Map(), active = null, displayed = null, disposed = false, writing = false, flushingQueue = false;
        var mobile = window.matchMedia('(max-width: 1023px)');
        var workQueued = false, reconcileUntil = 0, failureUntil = 0, postDiscardCheck = false;
        var privateExecution = { available: true, reason: 'ok', message: '' };
        var restored = false, selectionTarget = null, queue = [], overlayPreferredWork = null, overlayDismissedForTurn = false;
        var selectButton = byId('privateReportSelect');
        var versions = byId('privateReportVersions'), layout = byId('privateChatLayout');
        var docked = true;
        try { docked = localStorage.getItem('trellum-authoring-layout') !== 'float'; } catch (e) {}
        function layoutChat() {
            root.classList.toggle('authoring-docked', docked);
            layout.setAttribute('aria-pressed', String(docked));
            layout.textContent = docked ? 'Float chat' : 'Dock chat';
        }
        if (layout) {
            layoutChat();
            layout.addEventListener('click', function () {
                var messages = byId('assistantMessages');
                var atEnd = messages && messages.scrollHeight - messages.clientHeight - messages.scrollTop <= 2;
                docked = !docked; layoutChat();
                if (atEnd && assistant.scrollToBottom) assistant.scrollToBottom();
                try { localStorage.setItem('trellum-authoring-layout', docked ? 'dock' : 'float'); } catch (e) {}
            });
        }
        var sendQueueButton = byId('privateReportSend');
        var queuePane = byId('privateQueue');
        var opening = null, renderTimer = null, body = root.querySelector('.assistant-workspace-body');
        var loadingOverlay = byId('privateReportLoading'), loadingLabel = byId('privateReportLoadingLabel'), loadingCancel = byId('privateReportLoadingCancel');
        function setLoadingWork(workId, on, label) {
            document.querySelectorAll('#privateWorkList li.is-loading, .assistant-output-btn.is-loading').forEach(function (el) {
                el.classList.remove('is-loading');
                if (el.dataset.origLabel) { el.textContent = el.dataset.origLabel; delete el.dataset.origLabel; }
            });
            if (loadingOverlay) loadingOverlay.hidden = !on;
            if (!on) return;
            if (loadingLabel) loadingLabel.textContent = 'Opening ' + (label || 'report') + '…';
            if (workId) {
                var escWork = S.escSel(workId);
                var row = list.querySelector('li[data-work="' + escWork + '"]');
                if (row) row.classList.add('is-loading');
                root.querySelectorAll('.assistant-output-card[data-work="' + escWork + '"] .assistant-output-btn').forEach(function (btn) {
                    btn.classList.add('is-loading');
                });
            }
        }
        if (loadingCancel) loadingCancel.addEventListener('click', function () {
            if (opening && opening.cancel) opening.cancel();
        });
        function stopOpening() {
            clearTimeout(renderTimer);
            if (opening) opening.feedback.dispose();
            opening = null; pane.classList.remove('is-opening'); pane.inert = false;
            body.style.minHeight = '';
            frame.style.minHeight = '';
            setLoadingWork(null, false);
        }
        function beginOpening(height) {
            // Keep Chat mounted while the opaque report gets its intrinsic size.
            // A report-to-report switch retains the outgoing canvas height.
            if (root.classList.contains('has-private-report')) body.style.minHeight = height + 'px';
            pane.hidden = false; pane.inert = true; pane.classList.add('is-opening');
            reportStatus.textContent = '';
            var entry = selection();
            var label = (entry && entry.row && entry.row.title) || 'report';
            var cancelFn = function () { showReport(false); viewURL(null); chatView.focus({ preventScroll: true }); };
            setLoadingWork(entry && entry.row && entry.row.id, true, label);
            opening = { serial: reportGeneration, cancel: cancelFn, feedback: window.TrellumNavigationFeedback.start({
                root: pane, label: label,
                cancel: cancelFn
            }) };
            paintWorkSelection();
        }
        function finishOpening() {
            var pending = opening;
            if (!pending) return Promise.resolve(true);
            return pending.feedback.finish().then(function () {
                if (opening !== pending || pending.serial !== reportGeneration || document.hidden || disposed || publication.isOpen()) return false;
                stopOpening(); showReport(true); paintTabs(); return true;
            });
        }
        function queueKey() { return 'trellum-report-queue:' + root.dataset.assistantUser + ':' + base + ':' + conversation; }
        function saveQueue() { try { sessionStorage.setItem(queueKey(), JSON.stringify(queue)); } catch (e) {} }
        function formatDataTag(data) {
            if (!data || typeof data !== 'object') return '';
            if (data.type === 'chart-point') return ' [POINT: ' + data.series + ' @ ' + data.x + ' = ' + data.value + ']';
            if (data.type === 'chart-range') return ' [RANGE: ' + data.x_from + ' → ' + data.x_to + ']';
            return '';
        }
        function syncFrameQueue() {
            var native = frame.querySelector('iframe');
            if (!native || !native.trellumInteraction || !native.trellumInteraction.syncQueue || !displayed) return;
            var entry = selection();
            if (!entry) return;
            var mine = queue.filter(function (it) { return it.work === entry.row.id && it.revision === displayed.revision; }).map(function (it, idx) {
                return {
                    n: idx + 1, prompt: it.text, selector: (it.target && it.target.selector) || '',
                    kind: (it.target && it.target.kind) || 'Section', id: (it.target && it.target.id) || '',
                    title: (it.target && it.target.title) || '', section: (it.target && it.target.section) || '',
                    data: (it.target && it.target.data) || null
                };
            });
            native.trellumInteraction.syncQueue(mine);
        }
        function paintQueue() {
            var countNode = byId('privateQueueCount');
            countNode.textContent = String(queue.length);
            countNode.classList.toggle('zero', !queue.length);
            if (sendQueueButton) {
                sendQueueButton.hidden = !queue.length;
                sendQueueButton.textContent = 'Send ' + queue.length;
            }
            byId('privateQueueList').replaceChildren(); byId('privateQueueUse').disabled = !queue.length;
            queue.forEach(function (item, index) {
                var li = node('li', ''), title = node('strong', item.title + ' · ' + item.target.title + formatDataTag(item.target && item.target.data));
                var text = node('textarea', ''); text.value = item.text; text.maxLength = 2000;
                text.setAttribute('aria-label', 'Request for ' + item.title);
                text.addEventListener('input', function () { item.text = text.value; saveQueue(); syncFrameQueue(); });
                var remove = node('button', 'Remove'); remove.type = 'button'; remove.className = 'ui-btn ghost';
                remove.addEventListener('click', function () {
                    queue.splice(index, 1); saveQueue(); paintQueue(); syncFrameQueue();
                    var remaining = byId('privateQueueList').querySelectorAll('button');
                    var target = remaining[Math.min(index, remaining.length - 1)] || byId('privateQueueClose');
                    if (target) target.focus({ preventScroll: true });
                });
                li.append(title, text, remove); byId('privateQueueList').appendChild(li);
            });
        }
        function toggleQueue(on) {
            queuePane.hidden = !on;
            byId('privateReportQueue').setAttribute('aria-expanded', String(on));
            if (on && !pane.hidden) {
                if (queuePane.scrollIntoView) queuePane.scrollIntoView({ block: 'nearest' });
                var firstInput = queuePane.querySelector('textarea') || byId('privateQueueClose');
                if (firstInput) firstInput.focus({ preventScroll: true });
            }
        }
        byId('privateReportQueue').addEventListener('click', function () { paintQueue(); toggleQueue(queuePane.hidden); });
        byId('privateQueueClose').addEventListener('click', function () { toggleQueue(false); byId('privateReportQueue').focus(); });
        function queuedRequest(item) {
            return item.title + ' · ' + item.target.title + formatDataTag(item.target.data) + ': ' + item.text.trim();
        }
        function flushQueueToComposer(sendNow) {
            if (!queue.length || flushingQueue) return;
            var emptyItem = queue.find(function (item) { return !String(item.text || '').trim(); });
            if (emptyItem) {
                reportStatus.textContent = 'Enter a non-empty request for every queued item before sending.';
                toggleQueue(true);
                var target = queuePane.querySelectorAll('textarea')[queue.indexOf(emptyItem)];
                if (target) target.focus({ preventScroll: true });
                return;
            }
            if (sendNow && assistant.occupied()) {
                showOverlayQueueError('Chat is working. Your requests are still queued.');
                return;
            }
            var originalRefs = JSON.stringify(assistant.refs()), refs = assistant.refs().slice();
            var originalDraft = assistant.draft(), combined = originalDraft, originalQueue = JSON.stringify(queue);
            var serial = generation, previewSerial = reportGeneration;
            function current() { return !disposed && generation === serial && reportGeneration === previewSerial; }
            var unresolved = [];
            queue.forEach(function (item) {
                if (item.ref && !refs.some(function (r) { return r.kind === 'work' && r.id === item.ref.id && r.revision === item.ref.revision; })) {
                    refs.push(Object.assign({}, item.ref, { label: item.title, chart: null }));
                } else if (!item.ref && item.work && item.revision && !unresolved.some(function (u) { return u.work === item.work && u.revision === item.revision; })) {
                    unresolved.push({ work: item.work, revision: item.revision, title: item.title });
                }
                combined += '\n\n' + queuedRequest(item);
            });
            if (refs.length + unresolved.length > 8 || combined.length > 8000) {
                reportStatus.textContent = 'Reduce the queue to eight work references and 8,000 characters before moving it to the composer.';
                syncFrameQueue();
                return;
            }
            var finish = function () {
                if (!current()) return;
                if (assistant.draft() !== originalDraft || JSON.stringify(assistant.refs()) !== originalRefs ||
                    JSON.stringify(queue) !== originalQueue || assistant.occupied()) {
                    showOverlayQueueError('Your requests are still queued. Send them when the composer is ready.');
                    return;
                }
                refs = refs.map(function (ref) {
                    var item = ref.kind === 'work' && queue.find(function (q) {
                        return q.revision === ref.revision && (q.ref ? q.ref.id === ref.id : q.work === ref.work_id);
                    });
                    return item ? Object.assign({}, ref, { chart: null, label: item.title, queuedOrigin: true }) : ref;
                });
                assistant.refs(refs); assistant.draft(combined.trim()); byId('assistantInput').dispatchEvent(new Event('input'));
                queue = []; saveQueue(); paintQueue(); syncFrameQueue(); toggleQueue(false); overlay(true);
                if (sendNow && assistant.sendDraft() === false) showOverlayQueueError('Your requests are in the composer. Send them when Chat is ready.');
            };
            if (!unresolved.length) { finish(); return; }
            flushingQueue = true;
            var useBtn = byId('privateQueueUse');
            if (useBtn) useBtn.disabled = true;
            if (sendQueueButton) sendQueueButton.disabled = true;
            // Work context lookups share a single abortable request in the composer.
            unresolved.reduce(function (chain, u) {
                return chain.then(function () {
                    if (!current()) return;
                    return assistant.contextWork(u.work, u.revision, u.title, null, current, { attach: false }).then(function (ref) {
                        if (ref && !refs.some(function (r) { return r.kind === 'work' && r.id === ref.id && r.revision === ref.revision; })) {
                            refs.push(Object.assign({}, ref, { label: u.title, chart: null }));
                        }
                    });
                });
            }, Promise.resolve()).then(finish).catch(function (e) {
                if (!current()) return;
                showOverlayQueueError((e && e.message) || 'Could not resolve work reference for queued item.');
                syncFrameQueue();
            }).finally(function () {
                flushingQueue = false;
                if (useBtn && useBtn.isConnected) useBtn.disabled = !queue.length;
                if (sendQueueButton && sendQueueButton.isConnected) sendQueueButton.disabled = false;
            });
        }
        byId('privateQueueUse').addEventListener('click', function () { flushQueueToComposer(false); });
        if (sendQueueButton) sendQueueButton.addEventListener('click', function () { flushQueueToComposer(true); });
        var queueDraft = node('button', 'Queue request'); queueDraft.type = 'button'; queueDraft.className = 'ui-btn ghost'; queueDraft.id = 'privateQueueDraft'; queueDraft.hidden = true;
        byId('privateOverlayClose').before(queueDraft);
        function showOverlayQueueError(msg) {
            reportStatus.textContent = msg;
            var sys = byId('assistantSystemStatus');
            if (sys && root.classList.contains('authoring-overlay-open')) {
                var b = S.el('div', 'assistant-error-banner', msg);
                sys.hidden = false; sys.replaceChildren(b);
            }
        }
        queueDraft.addEventListener('click', function () {
            var entry = selection(), text = assistant.draft().trim();
            if (!displayed || !entry || !selectionTarget || !text) { showOverlayQueueError('Select an element and write a request before queuing.'); return; }
            if (queue.length >= 16 || text.length > 2000) { showOverlayQueueError('Queue up to 16 requests, each at most 2,000 characters.'); return; }
            queue.push({ work: entry.row.id, revision: displayed.revision, title: entry.row.title, target: selectionTarget.target, ref: selectionTarget.ref, text: text });
            assistant.draft(''); byId('assistantInput').dispatchEvent(new Event('input')); saveQueue(); paintQueue(); reportStatus.textContent = 'Request queued · not sent.';
        });
        selectButton.addEventListener('click', function () {
            var native = frame.querySelector('iframe'); if (native && native.trellumInteraction) native.trellumInteraction.select(selectButton.getAttribute('aria-pressed') !== 'true');
            overlay(false);
        });
        function viewStateKey(workId, revision) { return 'trellum-report-view:' + root.dataset.assistantUser + ':' + base + ':' + workId + ':' + revision; }

        function viewURL(work, kept, preparation) {
            var url = new URL(location.href);
            if (work) { url.searchParams.set('work', work); if (kept) url.searchParams.set('kept', '1'); else url.searchParams.delete('kept'); }
            else { url.searchParams.delete('work'); url.searchParams.delete('kept'); }
            if (preparation) url.searchParams.set('preparation', preparation); else url.searchParams.delete('preparation');
            if (url.href !== location.href) { history.pushState(Object.assign({}, history.state, { chatIndex: ((history.state || {}).chatIndex || 0) + 1 }), '', url); root.dispatchEvent(new CustomEvent('trellum:chat-view')); }
        }
        function shouldRestoreOverlay() {
            return !publication.isOpen() && !!active && (
                overlayPreferredWork === active
                || (!overlayDismissedForTurn && !!(assistant.isWorking && conversation && assistant.isWorking(conversation)))
            );
        }
        function overlay(on, opts) {
            var preserve = !!(opts && opts.preserve);
            root.classList.toggle('authoring-overlay-open', on);
            root.querySelector('.assistant-overlay-heading').hidden = !on;
            queueDraft.hidden = !on || !selectionTarget;
            byId('privateReportChat').setAttribute('aria-expanded', String(on));
            if (!preserve) {
                if (on) {
                    overlayPreferredWork = active || overlayPreferredWork;
                    overlayDismissedForTurn = false;
                } else {
                    overlayPreferredWork = null;
                    overlayDismissedForTurn = !!(assistant.isWorking && conversation && assistant.isWorking(conversation));
                }
            }
            if (on) {
                if (assistant.scrollToBottom) {
                    assistant.scrollToBottom();
                    requestAnimationFrame(function () {
                        if (root.classList.contains('authoring-overlay-open') && assistant.scrollToBottom) assistant.scrollToBottom();
                    });
                }
                byId('assistantInput').focus({ preventScroll: true });
            }
        }
        byId('privateReportChat').addEventListener('click', function () { overlay(!root.classList.contains('authoring-overlay-open')); });
        byId('privateOverlayClose').addEventListener('click', function () { overlay(false); byId('privateReportChat').focus({ preventScroll: true }); });
        root.addEventListener('keydown', function (e) {
            if (e.key !== 'Escape') return;
            var cp = byId('assistantContextPicker');
            if (cp && !cp.hidden) return;
            if (root.classList.contains('authoring-overlay-open')) {
                overlay(false); byId('privateReportChat').focus({ preventScroll: true }); e.preventDefault();
                return;
            }
            if (!pane.hidden && selectButton && selectButton.getAttribute('aria-pressed') === 'true') {
                var native = frame.querySelector('iframe');
                if (native && native.trellumInteraction) native.trellumInteraction.select(false);
                selectButton.setAttribute('aria-pressed', 'false');
                selectButton.focus({ preventScroll: true });
                e.preventDefault();
            }
        });
        function prefix() { return base + '/sessions/' + conversation; }
        function resetFrameChrome() {
            if (versions) versions.hidden = true;
            selectButton.disabled = true; selectButton.setAttribute('aria-pressed', 'false'); selectionTarget = null;
            displayed = null; keep.hidden = true; licence.hidden = true; source.removeAttribute('href');
            byId('privateReportLicenceText').textContent = '';
        }
        function clearFrame() {
            resetFrameChrome();
            frame.querySelectorAll('iframe').forEach(function (n) { if (n.trellumInteraction) n.trellumInteraction.close(); n.removeAttribute('srcdoc'); n.remove(); });
        }
        function stopReport(opts) {
            var preserveFrame = !!(opts && opts.preserveFrame);
            if (!pane.hidden) assistant.cancelContext();
            ++reportGeneration; clearTimeout(pollTimer);
            if (reportAbort) reportAbort.abort(); reportAbort = null;
            if (captureAbort) captureAbort.abort(); captureAbort = null;
            stopOpening();
            if (!root.classList.contains('has-private-report') && !preserveFrame) pane.hidden = true;
            if (preserveFrame) {
                resetFrameChrome();
            } else {
                frame.style.minHeight = '';
                clearFrame();
            }
            generatedDate.hidden = true; regenerate.hidden = true; cancel.hidden = prepare.hidden = true;
        }
        function pauseReport() {
            if (opening) { stopReport(); showReport(true); }
            assistant.cancelContext(); overlay(false); toggleQueue(false);
            clearTimeout(pollTimer);
            if (reportAbort) reportAbort.abort(); reportAbort = null;
        }
        function denied() {
            select(null);
            root.dispatchEvent(new CustomEvent('trellum:private-work-denied'));
        }
        function isVersionKept(r, disp) {
            return !!(r && disp && keptPreviewId(r) === disp.id && (!r.kept_revision_id || !disp.revision || r.kept_revision_id === disp.revision));
        }
        function request(path, controller, data) {
            var options = { credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal,
                headers: { 'X-Trellum-Chat-Actor': root.dataset.assistantUser, 'X-Trellum-Chat-Purpose': 'workspace', 'Accept': 'application/json' } };
            if (data !== undefined) {
                options.method = 'POST'; options.body = JSON.stringify(data); options.headers['Content-Type'] = 'application/json';
                var token = S.csrf();
                if (token) options.headers['X-CSRFToken'] = token;
            }
            var timer = setTimeout(function () { controller.abort(); }, 15000);
            return fetch(path, options).then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (j) {
                    if (!r.ok) { var e = new Error((j && j.error) || 'Private report unavailable.'); e.status = r.status; e.code = j && j.code; throw e; }
                    return j;
                });
            }).finally(function () { clearTimeout(timer); });
        }
        function action(path, data, success, opts) {
            if (writing || !conversation) return;
            var conversationScoped = !!(opts && opts.conversationScoped);
            var serial = generation, reportSerial = reportGeneration, controller = writeAbort = new AbortController();
            writing = true; keep.disabled = prepare.disabled = cancel.disabled = true;
            reportStatus.textContent = 'Saving…';
            request(path, controller, data).then(function (j) {
                if (disposed || generation !== serial || (!conversationScoped && reportGeneration !== reportSerial)) return;
                reportStatus.textContent = 'Saved.'; success(j);
            }).catch(function (e) {
                if (disposed || generation !== serial || (!conversationScoped && reportGeneration !== reportSerial)) return;
                if (e.code === 'developer_required') {
                    assistant.downgradeAuthoring();
                    reportStatus.textContent = e.message;
                    return;
                }
                if (e.status === 401 || e.status === 403 || e.status === 404) { denied(); return; }
                reportStatus.textContent = e.status ? e.message : 'Outcome unconfirmed. Reopen this work to check before trying again.';
            }).finally(function () {
                if (writeAbort === controller) {
                    writing = false; writeAbort = null; prepare.disabled = cancel.disabled = false;
                    keep.disabled = isVersionKept(selection() && selection().row, displayed);
                }
            });
        }
        var publication = window.TrellumPublicationReview(root, {
            prefix: prefix, request: request, refresh: refresh, pause: pauseReport, reset: stopReport, denied: denied,
            restore: function (preserveFrame) {
                if (!active) return;
                if (!preserveFrame) { activate(active); return; }
                var entry = selection();
                if (entry && entry.preparation) loadStatus(entry.preparation);
            }
        });
        root.addEventListener('trellum:workspace-read-only', function () {
            if (publication.isOpen()) {
                publication.close();
                var entry = selection();
                if (entry && entry.preparation) loadStatus(entry.preparation);
            }
        });
        root.addEventListener('trellum:workspace-repository-changed', function () {
            var entry = selection();
            if (entry && isPreviewableWork(entry.row)) {
                var pubBtn = byId('publicationReviewOpen');
                pubBtn.hidden = !showRepositoryActions();
                pubBtn.textContent = publicationLabel(entry.row);
            }
            if (displayed) keep.hidden = !showRepositoryActions();
            if (entry && !entry.preparation && !pane.hidden) {
                var doc = isDocWork(entry.row);
                var hasCurrentSource = doc ? !entry.row.capture_expired && !!entry.row.latest_revision
                    : !entry.row.candidate_expired_at && !!entry.row.candidate;
                if (hasCurrentSource) {
                    prepare.hidden = !canAuthor();
                    reportStatus.textContent = canAuthor() ? 'Prepare a validated preview.' : prepareUnavailable();
                }
            }
            refresh();
        });
        byId('publicationReviewOpen').addEventListener('click', function (event) {
            var entry = selection();
            if (entry && allowPublication(entry.row, event.currentTarget)) publication.open(entry.row);
        });
        function selection() { return active && open.get(active); }
        function paintVersions() {
            if (!versions) return;
            var entry = selection(), buttons = 0;
            var latest = entry && entry.row;
            versions.hidden = true;
            if (!displayed || !latest || isDocWork(latest)) return;
            ['previous', 'next'].forEach(function (direction) {
                var previous = direction === 'previous';
                var button = byId(previous ? 'privateReportPrevious' : 'privateReportNext');
                var target = displayed.versions[direction];
                // A new build may finish while an exact or kept preview stays open.
                if (!target && !previous && latest.preparation && latest.preview_number > entry.number
                    && latest.preparation !== displayed.preparation && !latest.preview_expired_at) {
                    target = {preparation: latest.preparation, number: latest.preview_number};
                }
                button.hidden = !target;
                if (!target) { button.onclick = null; return; }
                ++buttons;
                button.textContent = previous ? '← Previous v' + target.number : 'Next v' + target.number + ' →';
                button.onclick = function () {
                    if (writing || opening || !displayed || selection() !== entry || publication.isOpen()) return;
                    var isLatest = target.preparation === latest.preparation && target.number === latest.latest_number;
                    reopen(latest, false, false, isLatest ? null : target.preparation);
                };
            });
            versions.hidden = !buttons;
        }
        function paintTabs() {
            tabs.replaceChildren();
            open.forEach(function (entry, id) {
                var tab = node('button', entry.row.title || entry.row.label || 'Report work');
                tab.type = 'button'; tab.className = 'ui-btn ghost'; tab.setAttribute('role', 'tab');
                tab.setAttribute('aria-selected', String(id === active)); tab.tabIndex = id === active ? 0 : -1;
                tab.addEventListener('click', function () { activate(id); });
                tab.addEventListener('keydown', function (e) {
                    if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].indexOf(e.key) === -1) return;
                    e.preventDefault(); var ids = Array.from(open.keys()), i = ids.indexOf(active);
                    i = e.key === 'Home' ? 0 : e.key === 'End' ? ids.length - 1 : (i + (e.key === 'ArrowLeft' ? -1 : 1) + ids.length) % ids.length;
                    activate(ids[i]); tabs.querySelector('[aria-selected="true"]').focus();
                });
                tabs.appendChild(tab);
            });
        }
        function closeNavigation() { var button = document.querySelector('[data-console-shell].is-open [data-console-close]'); if (button) button.click(); }
        function showReport(on) {
            var wasReport = !pane.hidden;
            if (!on && wasReport) stopReport();
            assistant.closeAnalysis();
            pane.hidden = !on; root.classList.toggle('has-private-report', on);
            root.classList.toggle('show-private-report', on);
            if (!on) { overlay(false, { preserve: true }); toggleQueue(false); overlayDismissedForTurn = false; }
            chatView.setAttribute('aria-pressed', String(!on));
            reportView.setAttribute('aria-pressed', String(on));
            paintWorkSelection();
            byId('chatViewTitle').textContent = on && selection() ? selection().row.title || 'Private report' : 'Conversation';
            if (!on) {
                clearTimeout(pollTimer); if (reportAbort) reportAbort.abort(); publication.close();
                if (wasReport && assistant.scrollToBottom) assistant.scrollToBottom();
            } else if (!root.classList.contains('authoring-overlay-open') && shouldRestoreOverlay()) {
                overlay(true, { preserve: true });
            }
        }
        function isDocWork(r) { return !!(r && r.output_kind === 'analysis_document'); }
        function isPreviewableWork(r) {
            var k = (r && (r.output_kind || r.kind)) || 'report';
            return k === 'report' || k === 'analysis_document';
        }
        function keptPreviewId(r) { return isDocWork(r) ? r.kept_document_preview_id : r.kept_preview_id; }
        function workState(r) {
            if (!r.kept_revision_id) return 'Draft';
            // Source and output identities both matter; revision numbers are labels.
            var sourceMatches = r.latest_revision && r.latest_revision === r.kept_revision_id;
            var kp = keptPreviewId(r);
            var outputMatches = isDocWork(r)
                ? (r.preparation ? kp && r.preparation === r.kept_preparation && r.preview_revision === r.latest_revision : !kp)
                : (r.preparation
                    ? kp && r.preparation === r.kept_preparation
                        && r.preview_revision === r.latest_revision && r.preview_candidate === r.candidate
                    : !r.candidate && !kp);
            return sourceMatches && outputMatches ? 'Kept' : 'Changed';
        }
        function paintWorkSelection() {
            var selected = (opening || chatView.getAttribute('aria-pressed') !== 'true') && active;
            list.querySelectorAll('li[data-work]').forEach(function (li) {
                var on = li.dataset.work === selected;
                li.classList.toggle('is-selected', on);
                var button = li.querySelector('.assistant-work-open');
                if (on) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
            });
            var r = selected && visibleWork.get(selected), entry = selection();
            detail.hidden = !r;
            if (!r) { if (detail.childNodes.length) detail.replaceChildren(); return; }
            var state = workState(r);
            var stateText = { Draft: 'Working draft', Kept: 'Kept in this chat', Changed: 'Changes not kept' }[state];
            var versions = 'Latest source v' + r.latest_number;
            if (r.preview_number) versions += ' · Latest output from source v' + r.preview_number;
            if (r.kept_number) versions += ' · Kept source v' + r.kept_number + (r.kept_expired_at ? ' (generated data expired)' : keptPreviewId(r) ? ' with its exact output' : ' (source only)');
            var details = node('details', ''); details.className = 'assistant-work-detail-disclosure';
            var wasOpen = detail.querySelector('details') && detail.querySelector('details').open;
            if (wasOpen) details.open = true;
            var summary = node('summary', ''); summary.className = 'assistant-work-detail-summary';
            var badge = node('span', stateText); badge.className = 'assistant-work-detail-pill is-' + state.toLowerCase();
            var summaryMeta = node('span', versions + (r.generated_at ? ' · Generated ' + new Date(r.generated_at).toLocaleString() : ''));
            summaryMeta.className = 'assistant-work-detail-meta';
            var toggleText = node('span', 'Details'); toggleText.className = 'assistant-work-detail-toggle';
            summary.append(badge, summaryMeta, toggleText);
            details.appendChild(summary);
            var bodyWrap = node('div', ''); bodyWrap.className = 'assistant-work-detail-body';
            bodyWrap.appendChild(node('strong', r.title || r.label || 'Selected work'));
            bodyWrap.appendChild(node('p', r.kept_expired_at ? 'Kept source saved; generated data expired.' : state === 'Draft'
                ? 'Stored in this chat; configured cleanup may remove it.'
                : state === 'Kept' ? 'This exact version is kept in this chat.'
                    : 'The latest changes are not kept. Your kept version remains available.'));
            if (isPreviewableWork(r) && entry) {
                var viewed = (entry.kept ? r.kept_expired_at : r.preview_expired_at) ? 'Private generated data expired.' : displayed ? 'Viewing output from source v' + entry.number
                    : entry.preparation ? 'Opening output from source v' + entry.number : 'No prepared output open.';
                if (displayed) viewed += displayed.id === keptPreviewId(r) && displayed.revision === r.kept_revision_id
                    ? ' · This exact output is kept.' : ' · This output is not the kept output.';
                bodyWrap.appendChild(node('p', viewed));
                if (isDocWork(r) && r.capture_expired) bodyWrap.appendChild(node('p', 'Attached evidence capture expired; source remains saved.'));
            }
            bodyWrap.appendChild(node('p', r.kept_expired_at ? 'Your source remains saved in this chat.' : 'Keep retains this version in the chat. It does not share or publish it.'));
            details.appendChild(bodyWrap);
            // Unchanged polling must not repeat the live-region announcement.
            if (detail.textContent !== details.textContent) detail.replaceChildren(details);
        }
        function revisionLabel(entry) {
            var r = entry.row;
            if (!entry.preparation && !r.candidate && !isDocWork(r)) return 'Source v' + r.latest_number + ' · Not kept';
            return (isDocWork(r) ? 'Preview v' : 'Preview v') + (entry.number || r.latest_number || 1)
                + (r.kept_number ? ' · Kept v' + r.kept_number + ' stays pinned' : ' · Not kept')
                + (r.latest_number ? ' · Source v' + r.latest_number : '');
        }
        function renderUnbuiltDraftState(entry) {
            var r = entry.row;
            var v = r.latest_number || 1;
            var runState = r.latest_run_state || '';
            var card = node('div', '');
            card.className = 'assistant-draft-state';
            card.setAttribute('role', 'status');
            var heading, detailText, statusLine, actionLabel;
            if (runState === 'accepted' || runState === 'running') {
                heading = runState === 'accepted' ? 'Queued for report build…' : 'Building report preview…';
                detailText = 'Source v' + v + ' is ' + (runState === 'accepted' ? 'queued for' : 'running in') + ' the isolated sandbox. This view updates automatically when the preview is ready.';
                statusLine = heading;
                actionLabel = 'Back to chat';
            } else if (runState === 'failed' || runState === 'cancelled' || runState === 'unconfirmed') {
                heading = runState === 'unconfirmed' ? 'Report build outcome unconfirmed' : 'Report draft was not built';
                detailText = 'Source v' + v + ' is saved in this chat, but the latest build ' + (
                    runState === 'cancelled' ? 'was cancelled.' :
                    runState === 'unconfirmed' ? 'stopped with an unconfirmed outcome before producing output.' :
                    'failed before producing output.'
                );
                if (r.latest_run_diagnostic) detailText += ' Diagnostic: ' + r.latest_run_diagnostic;
                statusLine = heading + '.';
                actionLabel = 'Open chat';
            } else if (!privateExecution.available) {
                heading = 'Saved source draft — no rendered preview';
                detailText = 'Source v' + v + ' is saved in this chat, but it has not been built into a rendered report. ' + (privateExecution.message || 'Private report execution is not active on this deployment.');
                statusLine = 'Source v' + v + ' saved without a build.';
                actionLabel = 'Back to chat';
            } else {
                heading = 'Saved source draft — not built yet';
                detailText = 'Source v' + v + ' is saved in this chat, but no build has been run yet. Ask the assistant in chat to build this draft to generate an interactive preview.';
                statusLine = 'Source v' + v + ' has not been built yet.';
                actionLabel = 'Open chat';
            }
            var titleEl = node('h2', heading);
            var bodyEl = node('p', detailText);
            var actions = node('div', '');
            actions.className = 'assistant-draft-state-actions';
            var btn = node('button', actionLabel);
            btn.type = 'button';
            btn.className = 'ui-btn ghost';
            btn.addEventListener('click', function () {
                showReport(false);
                var inp = byId('assistantInput');
                if (inp && !inp.disabled) inp.focus({ preventScroll: true });
            });
            actions.appendChild(btn);
            card.append(titleEl, bodyEl, actions);
            frame.replaceChildren(card);
            reportStatus.textContent = statusLine;
        }
        function activate(id, restoring) {
            var previousHeight = body.getBoundingClientRect().height;
            if (id !== overlayPreferredWork) overlayPreferredWork = null;
            assistant.cancelContext(); overlay(false, { preserve: true });
            publication.close();
            var nextEntry = open.get(id);
            var keepOutgoing = !!(active && active !== id && !pane.hidden && nextEntry && isPreviewableWork(nextEntry.row) && nextEntry.preparation && frame.querySelector('iframe'));
            stopReport({ preserveFrame: keepOutgoing }); active = id;
            var entry = selection(); if (!entry) return;
            restored = true; closeNavigation();
            if (!isPreviewableWork(entry.row)) {
                showReport(false); assistant.analysis(entry.row); chatView.setAttribute('aria-pressed', 'false');
                paintWorkSelection();
                if (!restoring) viewURL(id); return;
            }
            var doc = isDocWork(entry.row);
            if (!restoring) viewURL(id, entry.kept, entry.exact && entry.preparation);
            byId('privateReportVersion').textContent = revisionLabel(entry);
            var pubBtn = byId('publicationReviewOpen');
            if (pubBtn) {
                pubBtn.textContent = publicationLabel(entry.row);
                pubBtn.hidden = !showRepositoryActions();
            }
            var closeBtn = byId('privateReportClose');
            if (closeBtn) closeBtn.textContent = doc ? 'Close analysis' : 'Close report';
            if (entry.preparation) { beginOpening(previousHeight); loadStatus(entry.preparation); }
            else if (doc) { showReport(true); paintTabs(); window.scrollTo(0, 0); reportStatus.textContent = !canAuthor() ? prepareUnavailable() : entry.row.capture_expired ? 'Attached evidence capture expired; source remains saved.' : 'Prepare a validated preview of this analysis.'; prepare.hidden = !canAuthor() || !!entry.row.capture_expired || !entry.row.latest_revision; regenerate.hidden = true; }
            else if (!entry.row.candidate) { showReport(true); paintTabs(); window.scrollTo(0, 0); prepare.hidden = true; regenerate.hidden = true; renderUnbuiltDraftState(entry); }
            else { showReport(true); paintTabs(); window.scrollTo(0, 0); reportStatus.textContent = !canAuthor() ? prepareUnavailable() : entry.row.candidate_expired_at ? 'Generated data expired. Your source is saved.' : 'Prepare a validated native preview of this private report.'; prepare.hidden = !canAuthor() || !!entry.row.candidate_expired_at || !entry.row.candidate; regenerate.hidden = !entry.row.candidate_expired_at || root.dataset.regenerationAuthor !== '1'; }
        }
        function reopen(row, kept, fresh, exactPreparation, restoring) {
            restored = true;
            var previous = open.get(row.id);
            if (!open.has(row.id) && open.size >= 25) open.delete(open.keys().next().value);
            open.set(row.id, { row: row, kept: kept, exact: !!exactPreparation, freshPrepare: !!fresh, number: kept ? row.kept_number : row.preview_number || row.latest_number,
                rendererRecovery: previous && previous.rendererRecovery,
                preparation: fresh ? null : kept ? row.kept_preparation : exactPreparation || row.pending_preparation || row.preparation });
            reportView.disabled = false; activate(row.id, restoring);
        }
        function reopenFromURL(row) {
            var params = new URL(location.href).searchParams;
            var kept = params.get('kept') === '1', preparation = params.get('preparation');
            reopen(row, kept, false, !kept && /^[0-9a-f-]{36}$/i.test(preparation || '') ? preparation : null, true);
        }
        function loadStatus(id) {
            if (document.hidden || disposed || pane.hidden || !conversation || publication.isOpen()) return;
            clearTimeout(pollTimer);
            if (reportAbort) reportAbort.abort();
            var serial = reportGeneration, chatSerial = generation, controller = reportAbort = new AbortController();
            var currentEntry = selection(), isDoc = isDocWork(currentEntry && currentEntry.row);
            if (!displayed && !opening) reportStatus.textContent = isDoc ? 'Loading analysis preview…' : 'Loading private preview…';
            var path = prefix() + (isDoc ? '/document-preparations/' : '/previews/') + encodeURIComponent(id);
            request(path, controller).then(function (j) {
                if (serial !== reportGeneration || chatSerial !== generation || controller.signal.aborted) return;
                if (j.work_id && j.work_id !== currentEntry.row.id) { denied(); return; }
                if (j.state === 'ready') {
                    cancel.hidden = prepare.hidden = true;
                    if (displayed && displayed.preparation === id) {
                        pollTimer = setTimeout(function () { loadStatus(id); }, 10000);
                        return;
                    }
                    var contentUrl = (isDoc && j.content_url) ? j.content_url : (path + '/content');
                    return request(contentUrl, controller).then(function (payload) {
                        if (serial !== reportGeneration || chatSerial !== generation || controller.signal.aborted || document.hidden) return;
                        var swapInPlace = !!frame.querySelector('iframe');
                        var holdHeight = swapInPlace ? Math.ceil(frame.getBoundingClientRect().height) : 0;
                        if (swapInPlace) resetFrameChrome();
                        else clearFrame();
                        if (holdHeight > 0) frame.style.minHeight = holdHeight + 'px';
                        var entry = selection(), workId = entry.row.id, revision = payload.revision, stateKey = viewStateKey(workId, revision), state;
                        var freshPrepare = !!(entry && entry.freshPrepare);
                        if (entry) entry.freshPrepare = false;
                        try { state = JSON.parse(sessionStorage.getItem(stateKey) || 'null'); } catch (e) {}
                        if (freshPrepare) {
                            state = state && typeof state === 'object' ? Object.assign({}, state, { pageScroll: 0, scroll: 0 }) : { pageScroll: 0, scroll: 0 };
                            try { sessionStorage.setItem(stateKey, JSON.stringify(state)); } catch (e) {}
                            window.scrollTo(0, 0);
                        }
                        var frameState = state && typeof state.pageScroll === 'number'
                            ? state
                            : Object.assign({}, state && typeof state === 'object' ? state : {}, { pageScroll: 0 });
                        function applyFrameQueue(items, sendAfter) {
                            if (serial !== reportGeneration || chatSerial !== generation || publication.isOpen() || !Array.isArray(items)) return;
                            if (sendAfter && !items.length) return;
                            var curEntry = selection();
                            var other = queue.filter(function (q) { return !(q.work === workId && q.revision === revision); });
                            var mapped = items.slice(0, 16).map(function (it) {
                                return {
                                    work: workId, revision: revision, title: (curEntry && curEntry.row.title) || payload.title,
                                    target: { id: it.id || '', kind: it.kind || 'Section', title: it.title || it.kind || 'Section', selector: it.selector || '', section: it.section || '', data: it.data || null, filters: it.filters || {} },
                                    ref: null, text: String(it.prompt || '').slice(0, 2000)
                                };
                            });
                            queue = other.concat(mapped).slice(0, 16);
                            saveQueue(); paintQueue();
                            if (sendAfter) flushQueueToComposer(true);
                        }
                        window.TrellumNativeFrame(frame, payload, true, {
                            preservePrevious: swapInPlace,
                            state: frameState,
                            onLayoutReady: function () {
                                if (serial !== reportGeneration || chatSerial !== generation || document.hidden || publication.isOpen()) return false;
                                clearTimeout(renderTimer); frame.style.minHeight = ''; return finishOpening();
                            },
                            onReady: function () { if (serial === reportGeneration && chatSerial === generation) { selectButton.disabled = false; syncFrameQueue(); } },
                            onSelecting: function (on) { if (serial === reportGeneration) { selectButton.setAttribute('aria-pressed', String(on)); if (!on && !root.classList.contains('authoring-overlay-open')) selectButton.focus({ preventScroll: true }); } },
                            onState: function (value) { if (serial === reportGeneration && chatSerial === generation) { try { sessionStorage.setItem(stateKey, JSON.stringify(value)); } catch (e) {} } },
                            onOpenQueue: function (on) { if (serial === reportGeneration && chatSerial === generation && on) { paintQueue(); toggleQueue(true); } },
                            onQueueSync: function (items) { applyFrameQueue(items, false); },
                            onQueueSend: function (items) { applyFrameQueue(items, true); },
                            onSelect: function (target) {
                                if (serial !== reportGeneration || chatSerial !== generation || publication.isOpen() || !target || typeof target.title !== 'string' || typeof target.kind !== 'string' || target.title.length > 200) return;
                                root.classList.toggle('authoring-overlay-left', !!(target.position && typeof target.position.x === 'number' && target.position.x > .5 && target.position.x <= 1));
                                selectionTarget = null; queueDraft.hidden = true;
                                assistant.contextWork(workId, revision, payload.title + ' · ' + (target.title || target.kind), { title: target.title || target.kind, kind: target.kind, id: target.id, filters: target.filters || {} }, function () { return serial === reportGeneration && chatSerial === generation && !pane.hidden; }).then(function (ref) {
                                    if (serial !== reportGeneration || chatSerial !== generation || publication.isOpen()) return;
                                    selectionTarget = { target: Object.assign({}, target, { title: target.title || target.kind }), ref: ref }; queueDraft.hidden = false;
                                }).catch(function (e) { if (serial === reportGeneration) reportStatus.textContent = e.message; });
                                overlay(true);
                            },
                            onChartCaptured: function (cap) {
                                if (serial !== reportGeneration || chatSerial !== generation || !cap) return;
                                if (!cap.ok) { reportStatus.textContent = cap.error || 'Could not capture chart.'; return; }
                                var capOp = S.uuid();
                                var capNote = (typeof cap.note === 'string' ? cap.note.trim().slice(0, 1000) : '');
                                reportStatus.textContent = 'Capturing chart as analysis evidence…';
                                if (captureAbort) captureAbort.abort();
                                var capController = captureAbort = new AbortController();
                                request(prefix() + '/captures', capController, {
                                    operation_uuid: capOp,
                                    origin: 'private_chart',
                                    note: capNote,
                                    payload: {
                                        work_id: workId,
                                        revision_id: revision,
                                        preview_id: payload.id,
                                        component_id: cap.component_id || '',
                                        component_title: cap.component_title || '',
                                        filters: (cap.filters && typeof cap.filters === 'object' && !Array.isArray(cap.filters)) ? cap.filters : {},
                                        captured_at: cap.captured_at || new Date().toISOString(),
                                        png_base64: cap.image_base64 || ''
                                    }
                                }).then(function () {
                                    if (serial !== reportGeneration || chatSerial !== generation) return;
                                    reportStatus.textContent = capNote ? 'Chart & context added to workspace evidence.' : 'Chart added to workspace evidence.';
                                    if (assistant.refreshCaptures) assistant.refreshCaptures();
                                }).catch(function (err) {
                                    if (serial !== reportGeneration || chatSerial !== generation || capController.signal.aborted) return;
                                    reportStatus.textContent = (err && err.message) || 'Could not capture chart.';
                                }).finally(function () {
                                    if (captureAbort === capController) captureAbort = null;
                                });
                            }
                        });
                        clearTimeout(renderTimer);
                        renderTimer = setTimeout(function () {
                            if (serial !== reportGeneration || chatSerial !== generation || document.hidden || publication.isOpen()) return;
                            clearFrame(); reportStatus.textContent = 'The report could not finish opening. Reconnecting…';
                            finishOpening(); pollTimer = setTimeout(function () { loadStatus(id); }, 2000);
                        }, 15000);
                        // Retain identifiers, never the delivered HTML envelope.
                        displayed = { preparation: id, revision: payload.revision, id: payload.id, versions: payload.versions || {} };
                        entry.row = Object.assign({}, entry.row, {title: payload.title});
                        entry.number = payload.revision_number;
                        paintVersions();
                        if (!opening) byId('chatViewTitle').textContent = payload.title;
                        byId('privateReportVersion').textContent = revisionLabel(entry);
                        var isKept = isVersionKept(entry.row, displayed);
                        keep.hidden = !showRepositoryActions(); keep.textContent = isKept ? 'Kept this version' : 'Keep this version';
                        keep.disabled = isKept;
                        paintWorkSelection();
                        source.href = payload.source_url; byId('privateReportLicenceText').textContent = payload.licence_text; licence.hidden = false;
                        reportStatus.textContent = ''; paintTabs(); refresh();
                        pollTimer = setTimeout(function () { loadStatus(id); }, 10000);
                    });
                }
                if (j.state === 'data_expired') {
                    clearFrame(); generatedDate.textContent = j.generated_at ? 'Generated ' + new Date(j.generated_at).toLocaleString() + (isDoc ? ' · Source remains saved.' : ' · Regeneration uses current data; sending may use AI.') : (isDoc ? 'Preview expired. Source remains saved.' : 'Regeneration uses current data; sending may use AI.'); generatedDate.hidden = false; cancel.hidden = prepare.hidden = true; regenerate.hidden = isDoc || root.dataset.regenerationAuthor !== '1'; reportStatus.textContent = j.message; finishOpening(); return;
                }
                if (j.state === 'accepted' || j.state === 'running') {
                    var activeEntry = selection();
                    if (activeEntry) activeEntry.freshPrepare = true;
                    cancel.hidden = false; prepare.hidden = true; reportStatus.textContent = displayed ? 'Updating native report…' : 'Preparing native report…';
                    finishOpening();
                    pollTimer = setTimeout(function () { loadStatus(id); }, 1000);
                } else { clearFrame(); reportStatus.textContent = j.message || 'Preparation ' + j.state + '.'; prepare.hidden = !canAuthor(); finishOpening(); }
            }).catch(function (e) {
                if (serial !== reportGeneration || chatSerial !== generation || reportAbort !== controller) return;
                clearFrame();
                if (e.status === 401 || e.status === 403 || e.status === 404) { denied(); return; }
                var entry = selection(), row = entry && entry.row;
                if (canAuthor() && e.status === 409 && e.code === 'renderer_changed' && !isDoc && !document.hidden && !pane.hidden
                        && !publication.isOpen() && !writing && entry && entry === currentEntry && entry.preparation === id
                        && !entry.kept && !entry.exact && row.preparation === id && row.kept_preparation !== id
                        && row.latest_revision && row.preview_revision === row.latest_revision
                        && row.candidate && row.preview_candidate === row.candidate && entry.rendererRecovery !== row.candidate) {
                    entry.rendererRecovery = row.candidate;
                    finishOpening();
                    prepareReport(entry, id);
                    return;
                }
                if (e.status === 409) { reportStatus.textContent = e.message; prepare.hidden = !canAuthor(); }
                else { reportStatus.textContent = 'Reconnecting to private report…'; pollTimer = setTimeout(function () { loadStatus(id); }, 2000); }
                finishOpening();
            }).finally(function () { if (reportAbort === controller) reportAbort = null; });
        }
        // Native details retain disclosure state; the shared picker-style popover
        // layer keeps the action panel inside the drawer without scroll clipping.
        function closeWorkMenu(details, focus) {
            var panel = details.querySelector('.assistant-work-menu');
            if (panel.hidePopover && panel.matches(':popover-open')) panel.hidePopover();
            details.open = false;
            details.querySelector('summary').setAttribute('aria-expanded', 'false');
            if (focus) details.querySelector('summary').focus({ preventScroll: true });
        }
        function positionWorkMenu(details) {
            if (details.closest('[inert]')) { closeWorkMenu(details, false); return; }
            var panel = details.querySelector('.assistant-work-menu'), rect = details.querySelector('summary').getBoundingClientRect();
            var viewport = window.visualViewport, left = viewport ? viewport.offsetLeft : 0, top = viewport ? viewport.offsetTop : 0;
            var width = viewport ? viewport.width : innerWidth, height = viewport ? viewport.height : innerHeight;
            panel.style.maxHeight = Math.max(0, height - 16) + 'px';
            panel.style.left = Math.max(left + 8, Math.min(rect.right - panel.offsetWidth, left + width - panel.offsetWidth - 8)) + 'px';
            var y = rect.bottom + 4;
            if (y + panel.offsetHeight > top + height - 8) y = rect.top - panel.offsetHeight - 4;
            panel.style.top = Math.max(top + 8, Math.min(y, top + height - panel.offsetHeight - 8)) + 'px';
        }
        function syncWorkMenu(details) {
            var panel = details.querySelector('.assistant-work-menu');
            details.querySelector('summary').setAttribute('aria-expanded', String(details.open));
            if (details.open) {
                if (panel.showPopover && !panel.matches(':popover-open')) panel.showPopover();
                positionWorkMenu(details);
            } else if (panel.hidePopover && panel.matches(':popover-open')) panel.hidePopover();
        }
        list.addEventListener('keydown', function (e) {
            var details = e.target.closest('.assistant-work-actions[open]');
            if (e.key === 'Escape' && details) { e.preventDefault(); e.stopPropagation(); closeWorkMenu(details, true); }
        });
        document.addEventListener('click', function (e) {
            list.querySelectorAll('.assistant-work-actions[open]').forEach(function (details) {
                if (!details.contains(e.target)) closeWorkMenu(details, false);
            });
        });
        list.addEventListener('focusout', function (e) {
            var details = e.target.closest('.assistant-work-actions[open]');
            if (details && e.relatedTarget && !details.contains(e.relatedTarget)) closeWorkMenu(details, false);
        });
        window.addEventListener('resize', function () {
            list.querySelectorAll('.assistant-work-actions[open]').forEach(positionWorkMenu);
        });
        document.addEventListener('scroll', function (e) {
            list.querySelectorAll('.assistant-work-actions[open]').forEach(function (details) {
                if (!details.querySelector('.assistant-work-menu').contains(e.target)) positionWorkMenu(details);
            });
        }, true);
        function refresh() {
            clearTimeout(workTimer);
            if (!conversation || disposed || document.hidden) return;
            if (workAbort) { workQueued = true; return; }
            var serial = generation, readPage = page, listSerial = ++workGeneration, controller = workAbort = new AbortController();
            request(prefix() + '/work?page=' + page, controller).then(function (j) {
                if (serial !== generation || readPage !== page || listSerial !== workGeneration || controller.signal.aborted) return;
                failureUntil = 0;
                postDiscardCheck = false;
                if (j.private_execution && typeof j.private_execution === 'object') {
                    privateExecution = j.private_execution;
                }
                var pending = j.work.some(function (row) {
                    return !!row.pending_preparation || row.latest_run_state === 'accepted' || row.latest_run_state === 'running';
                });
                if (pending && !reconcileUntil) reconcileUntil = Date.now() + 300000;
                if (!pending) reconcileUntil = 0;
                if (pending && Date.now() < reconcileUntil) workTimer = setTimeout(refresh, 1000);
                assistant.outputs(j.work);
                var expanded = Array.from(list.querySelectorAll('li[data-work]')).filter(function (item) { return item.querySelector('details[open]'); }).map(function (item) { return item.dataset.work; });
                var focused = document.activeElement, focusedItem = focused.closest('li[data-work]');
                var focusWork = focusedItem && list.contains(focusedItem) ? focusedItem.dataset.work : null;
                var focusAction = focused.dataset.workAction, focusTrigger = focused.tagName === 'SUMMARY';
                visibleWork = new Map(j.work.map(function (r) { return [r.id, r]; }));
                var existingWork = new Map();
                Array.from(list.children).forEach(function (item) {
                    if (item.dataset.work) existingWork.set(item.dataset.work, item);
                });
                existingWork.forEach(function (item, wid) {
                    if (!visibleWork.has(wid)) item.remove();
                });
                listStatus.textContent = '';
                byId('workPrevious').disabled = !j.has_previous; byId('workNext').disabled = !j.has_next;
                var workCursor = list.firstElementChild;
                j.work.forEach(function (r) {
                    if (r.latest_revision) {
                        var currentRefs = assistant.refs(), refsChanged = false;
                        currentRefs.forEach(function (ref) {
                            if (ref.kind === 'work' && ref.work_id === r.id && !ref.chart && !ref.queuedOrigin &&
                                ref.revision !== r.latest_revision) {
                                ref.revision = r.latest_revision; refsChanged = true;
                            }
                        });
                        if (refsChanged) assistant.refs(currentRefs);
                    }
                    var entry = open.get(r.id);
                    if (entry) {
                        var prevCandidate = entry.row.candidate;
                        var prevRevision = entry.row.latest_revision;
                        var doc = isDocWork(r);
                        var sameSource = doc ? (prevRevision === r.latest_revision) : (prevCandidate === r.candidate);
                        entry.row = r;
                        var isPinned = !!(entry.kept || entry.exact || (displayed && keptPreviewId(r) && displayed.id === keptPreviewId(r)));
                        // Exact kept or displayed output identities never move with metadata.
                        var admitted = doc
                            ? (r.pending_preparation || (r.preview_revision === r.latest_revision && r.preparation))
                            : (r.pending_preparation || (r.preview_candidate === r.candidate && r.preview_revision === r.latest_revision && r.preparation));
                        if (!isPinned && admitted && entry.preparation !== admitted) {
                            if ((sameSource || !prevCandidate) && !entry.preparation && !displayed) {
                                entry.preparation = admitted;
                                entry.freshPrepare = true;
                                entry.number = r.preview_number || r.latest_number;
                                if (active === r.id && !pane.hidden && !publication.isOpen()) loadStatus(entry.preparation);
                            } else if (!sameSource && (doc ? prevRevision : prevCandidate)) {
                                entry.preparation = admitted;
                                entry.freshPrepare = true;
                                entry.number = r.preview_number || r.latest_number;
                                if (active === r.id && !pane.hidden && !publication.isOpen()) {
                                    byId('privateReportVersion').textContent = revisionLabel(entry);
                                    loadStatus(entry.preparation);
                                }
                            }
                        } else if (active === r.id && !pane.hidden && !publication.isOpen() && !doc && !entry.preparation && !displayed && !r.candidate) {
                            renderUnbuiltDraftState(entry);
                        }
                        if (active === r.id) {
                            byId('privateReportVersion').textContent = revisionLabel(entry);
                            paintVersions();
                            if (displayed && !writing) {
                                var keptMatch = isVersionKept(r, displayed);
                                keep.textContent = keptMatch ? 'Kept this version' : 'Keep this version';
                                keep.disabled = keptMatch;
                            }
                        }
                    }
                    var outputKind = r.output_kind || r.kind || 'report';
                    var isDoc = outputKind === 'analysis_document';
                    var analysis = outputKind === 'analysis' || outputKind === 'source';
                    var kindLabel = isDoc ? (r.document_format === 'presentation' ? 'Presentation' : 'Analysis')
                        : outputKind === 'report' ? 'Report'
                        : outputKind === 'analysis' ? 'Analysis' : 'Source work';
                    var title = r.title || r.label || kindLabel + ' · ' + r.id.slice(0, 8);
                    var sig = JSON.stringify([
                        root.dataset.repositoryState, outputKind, r.document_format || '', !!r.capture_expired, title, workState(r),
                        r.preparation || '', r.pending_preparation || '',
                        r.preview_number || 0, r.kept_preparation || '', r.kept_number || 0,
                        r.candidate || '', r.preview_candidate || '',
                        r.latest_run_state || '', r.latest_run_diagnostic || '',
                        r.candidate_expired_at || '', r.preview_expired_at || '', r.kept_expired_at || ''
                    ]);
                    var reused = existingWork.get(r.id);
                    if (reused && reused.dataset.workSig === sig) {
                        reused._row = r;
                        if (reused !== workCursor) list.insertBefore(reused, workCursor);
                        workCursor = reused.nextElementSibling;
                        root.querySelectorAll('.assistant-output-card').forEach(function (card) { if (card.dataset.work === r.id) { card.querySelector('.assistant-output-title').textContent = title; } });
                        if (!restored && new URL(location.href).searchParams.get('work') === r.id) {
                            reopenFromURL(r);
                        }
                        return;
                    }
                    var li = node('li', ''), label = node('button', '');
                    li.dataset.workSig = sig;
                    li._row = r;
                    var caption = node('span', ''); caption.className = 'assistant-tree-caption'; caption.appendChild(node('span', title));
                    label.append(byId('chatTreeIcon-' + (analysis ? 'analysis' : 'report')).content.firstElementChild.cloneNode(true), caption);
                    li.dataset.work = r.id; label.dataset.work = r.id; label.type = 'button'; label.className = 'ui-btn ghost assistant-work-open';
                    if (active === r.id && (opening || chatView.getAttribute('aria-pressed') !== 'true')) label.setAttribute('aria-current', 'page');
                    label.title = title;
                    var st = workState(r);
                    var badge = node('span', st); badge.className = 'ui-badge assistant-work-badge is-' + st.toLowerCase();
                    label.appendChild(badge);
                    label.addEventListener('click', function () { reopen(li._row || r, false); });
                    li.appendChild(label);
                    var actions = node('details', ''), trigger = node('summary', ''), menu = node('div', '');
                    actions.className = 'assistant-work-actions'; actions.setAttribute('data-console-tree', '');
                    trigger.appendChild(byId('chatTreeIcon-more').content.firstElementChild.cloneNode(true));
                    trigger.setAttribute('aria-label', kindLabel + ' actions: ' + title);
                    trigger.title = kindLabel + ' actions'; trigger.setAttribute('aria-haspopup', 'dialog');
                    menu.className = 'assistant-work-menu'; menu.id = 'work-actions-' + r.id;
                    menu.setAttribute('popover', 'manual'); menu.setAttribute('role', 'dialog');
                    menu.setAttribute('aria-label', kindLabel + ' actions: ' + title);
                    trigger.setAttribute('aria-controls', menu.id);
                    actions.append(trigger, menu); li.appendChild(actions);
                    trigger.addEventListener('click', function (e) {
                        e.preventDefault();
                        list.querySelectorAll('.assistant-work-actions[open]').forEach(function (other) { if (other !== actions) closeWorkMenu(other, false); });
                        actions.open = !actions.open; syncWorkMenu(actions);
                    });
                    actions.addEventListener('toggle', function () { if (actions.isConnected) syncWorkMenu(actions); });
                    function button(text, fn, danger) {
                        var b = node('button', text); b.type = 'button'; b.className = 'ui-btn' + (danger ? ' danger' : ' ghost');
                        b.dataset.workAction = text.replace(/ v\d+$/, '');
                        b.addEventListener('click', function () { closeWorkMenu(actions, true); fn(trigger); }); menu.appendChild(b);
                    }
                    if (!isDoc && root.dataset.regenerationAuthor === '1' && (r.candidate_expired_at || r.preview_expired_at || r.kept_expired_at)) button('Regenerate / Open in Chat', function () { regenerateWork(r); });
                    if (isPreviewableWork(r) && showRepositoryActions()) button(publicationLabel(r), function (opener) {
                        if (!allowPublication(r, opener)) return;
                        reopen(r, false); publication.open(r);
                    });
                    if (r.preparation) button('Open preview v' + r.preview_number, function () { reopen(r, false, false, r.preparation); });
                    else if (isDoc && r.latest_revision) button('Open draft', function () { reopen(r, false); });
                    else if (r.candidate && !analysis) button('Open report', function () { reopen(r, false); });
                    if (canAuthor() && isDoc && r.latest_revision && r.preparation && !r.pending_preparation && r.preview_revision !== r.latest_revision)
                        button('Prepare latest preview', function () { reopen(r, false, true); });
                    else if (canAuthor() && r.candidate && r.preparation && !r.pending_preparation && r.preview_candidate !== r.candidate)
                        button('Prepare latest result', function () { reopen(r, false, true); });
                    if (r.kept_preparation && r.kept_preparation !== r.preparation)
                        button('Open kept v' + r.kept_number, function () { reopen(r, true); });
                    button('Discard', function () {
                        if (writing || !conversation) return;
                        var hasChatOutputs = !!(r.candidate || r.result_url || r.preparation);
                        var confirmMsg = hasChatOutputs
                            ? 'Discard this private work, all its revisions and kept previews? Because this chat already produced outputs from it, discarding will also make this conversation unavailable for new turns.'
                            : 'Discard this private work, all its revisions and kept previews?';
                        if (!window.confirm(confirmMsg)) return;
                        if (active === r.id) stopReport();
                        action(prefix() + '/work/' + r.id + '/discard', {}, function () {
                            open.delete(r.id);
                            if (active === r.id) { active = null; showReport(false); viewURL(null); }
                            paintTabs(); reportView.disabled = !open.size; postDiscardCheck = true; refresh();
                        }, { conversationScoped: true });
                    }, true);
                    if (reused) reused.replaceWith(li);
                    else list.insertBefore(li, workCursor);
                    workCursor = li.nextElementSibling;
                    actions.open = expanded.indexOf(r.id) >= 0; syncWorkMenu(actions);
                    root.querySelectorAll('.assistant-output-card').forEach(function (card) { if (card.dataset.work === r.id) { card.querySelector('.assistant-output-title').textContent = r.title || r.label || kindLabel + ' · ' + r.id.slice(0, 8); } });
                    if (!restored && new URL(location.href).searchParams.get('work') === r.id) {
                        reopenFromURL(r);
                    }
                });
                if (!restored) {
                    var wantedWork = new URL(location.href).searchParams.get('work');
                    if (wantedWork && !visibleWork.has(wantedWork) && j.pagination && j.pagination.has_next && page < 10) {
                        ++page; refresh(); return;
                    }
                    restored = true;
                }
                paintWorkSelection();
                syncTreeVisibility();
                if (focusWork && (!focused || !focused.isConnected)) {
                    var replacement = Array.from(list.children).find(function (item) { return item.dataset.work === focusWork; });
                    var target = replacement && (focusAction
                        ? Array.from(replacement.querySelectorAll('[data-work-action]')).find(function (b) { return b.dataset.workAction === focusAction; })
                        : replacement.querySelector(focusTrigger ? 'summary' : '.assistant-work-open'));
                    (target || (replacement && replacement.querySelector('summary')) || chatView).focus({ preventScroll: true });
                }
            }).catch(function (e) {
                if (serial !== generation || readPage !== page || listSerial !== workGeneration) return;
                if (e.status === 401 || e.status === 403 || e.status === 404) {
                    if (postDiscardCheck && (e.status === 403 || e.status === 404)) {
                        postDiscardCheck = false;
                        var deadConversation = conversation;
                        select(null);
                        root.dispatchEvent(new CustomEvent('trellum:conversation-unavailable', {
                            detail: {
                                id: deadConversation,
                                status: e.status,
                                message: 'Private work was discarded and this conversation is now unavailable. Delete it or start a new chat.'
                            }
                        }));
                        return;
                    }
                    denied(); return;
                }
                listStatus.textContent = 'Reconnecting to private work…';
                syncTreeVisibility();
                if (!failureUntil) failureUntil = Date.now() + 300000;
                if (Date.now() < failureUntil) workTimer = setTimeout(refresh, 2000);
            }).finally(function () {
                if (workAbort !== controller) return;
                workAbort = null;
                if (workQueued) { workQueued = false; refresh(); }
            });
        }
        function syncTreeVisibility() {
            if (!selectedTree) return;
            var hasWork = list.children.length > 0 || !!(listStatus && listStatus.textContent.trim())
                || !byId('workPrevious').disabled || !byId('workNext').disabled;
            selectedTree.hidden = !conversation || !hasWork;
        }
        function select(id) {
            if (conversation && String(id) === String(conversation)) { refresh(); return; }
            publication.close();
            ++generation; ++workGeneration; stopReport(); clearTimeout(workTimer);
            if (workAbort) workAbort.abort(); if (regenAbort) regenAbort.abort(); if (writeAbort) writeAbort.abort();
            workAbort = null; regenAbort = null; workQueued = false; reconcileUntil = failureUntil = 0; postDiscardCheck = false;
            overlayPreferredWork = null; overlayDismissedForTurn = false;
            byId('privateReportChat').classList.remove('is-working');
            conversation = id; queue = []; if (id) {
                try {
                    queue = JSON.parse(sessionStorage.getItem(queueKey()) || '[]').filter(function (item) {
                        var validRef = item && (item.ref === null && typeof item.work === 'string' || (item.ref && item.ref.kind === 'work' && typeof item.ref.id === 'string'));
                        return item && typeof item.text === 'string' && item.text.length <= 2000 && item.target && typeof item.target.title === 'string' && validRef && typeof item.title === 'string';
                    }).slice(0, 16);
                } catch (e) {}
            } paintQueue(); restored = false; page = 1; open.clear(); active = null; visibleWork.clear(); list.replaceChildren(); tabs.replaceChildren();
            showReport(false); reportView.disabled = true;
            byId('workPrevious').disabled = byId('workNext').disabled = true;
            listStatus.textContent = '';
            syncTreeVisibility();
            if (id) refresh();
        }
        function regenerateWork(row, preparation) {
            if (writing || !conversation || document.hidden) return;
            if (regenAbort) regenAbort.abort();
            var controller = regenAbort = new AbortController(), serial = generation;
            var statusEl = pane.hidden ? byId('chatStatus') : reportStatus;
            request(prefix() + '/work/' + row.id + '/regeneration' + (preparation ? '?preparation=' + encodeURIComponent(preparation) : ''), controller).then(function (j) {
                if (controller.signal.aborted || serial !== generation || disposed) return;
                var refs = assistant.refs().slice(), draft = assistant.draft();
                var matchIdx = refs.findIndex(function (ref) {
                    return ref.kind === j.context.kind && ref.id === j.context.id &&
                        (!ref.queuedOrigin || ref.revision === j.context.revision);
                });
                if (matchIdx >= 0) {
                    refs[matchIdx] = Object.assign({}, refs[matchIdx], { revision: j.context.revision, label: j.context.label });
                } else {
                    refs.push(j.context);
                }
                var text = row.edit ? draft : (draft ? draft + '\n\n' + j.prompt : j.prompt);
                if (refs.length > 8 || text.length > 8000) { if (statusEl) statusEl.textContent = 'Your draft is retained. Make room in the composer before adding the regeneration request.'; return; }
                assistant.refs(refs); assistant.draft(text); byId('assistantInput').dispatchEvent(new Event('input'));
                showReport(false); viewURL(null); assistant.focus();
            }).catch(function (e) {
                if (controller.signal.aborted || serial !== generation) return;
                if (e.status === 401 || e.status === 403 || e.status === 404) { denied(); return; }
                if (statusEl) statusEl.textContent = e.message || 'Source context is temporarily unavailable. Your draft is retained.';
            }).finally(function () {
                if (regenAbort === controller) regenAbort = null;
            });
        }
        root.addEventListener('trellum:regenerate-work', function (e) { regenerateWork(e.detail); });
        regenerate.addEventListener('click', function () { var entry = selection(); if (entry) regenerateWork(entry.row, entry.preparation); });
        keep.addEventListener('click', function (event) {
            if (!displayed || writing || !assistant.allowRepositoryAction('keep', event.currentTarget)) return;
            var pin = displayed, entry = selection(), doc = isDocWork(entry && entry.row);
            var keepPath = prefix() + (doc ? '/document-preparations/' : '/previews/') + pin.preparation + '/keep';
            action(keepPath, {}, function (j) {
                if (doc) {
                    entry.row.kept_document_preview_id = j.kept_document_preview;
                } else {
                    entry.row.kept_preview_id = j.kept_preview;
                }
                entry.row.kept_revision_id = j.kept_revision;
                entry.row.kept_preparation = pin.preparation;
                entry.row.kept_number = entry.number;
                entry.row.kept_expired_at = null;
                var listed = visibleWork.get(entry.row.id);
                if (listed && listed !== entry.row) {
                    if (doc) listed.kept_document_preview_id = j.kept_document_preview;
                    else listed.kept_preview_id = j.kept_preview;
                    listed.kept_revision_id = j.kept_revision;
                    listed.kept_preparation = pin.preparation; listed.kept_number = entry.number;
                    listed.kept_expired_at = null;
                }
                keep.textContent = 'Kept this version'; keep.disabled = true;
                byId('privateReportVersion').textContent = revisionLabel(entry);
                paintWorkSelection(); refresh();
            });
        });
        function prepareReport(entry, replacePreparation) {
            if (!canAuthor()) return;
            var doc = isDocWork(entry.row);
            var candidate = entry.row.candidate, revision = entry.row.latest_revision;
            var prepPath = doc
                ? (prefix() + '/work/' + entry.row.id + '/revisions/' + revision + '/prepare')
                : (prefix() + '/candidates/' + candidate + '/prepare');
            var data = replacePreparation
                ? { idempotency_key: 'renderer-refresh:' + replacePreparation, replace_preparation: replacePreparation }
                : { idempotency_key: S.uuid() };
            action(prepPath, data, function (j) {
                if (replacePreparation && (selection() !== entry || entry.preparation !== replacePreparation
                        || entry.row.candidate !== candidate || entry.row.latest_revision !== revision || publication.isOpen())) return;
                entry.preparation = j.id; entry.kept = false; entry.freshPrepare = true; prepare.hidden = true;
                if (selection() === entry) viewURL(entry.row.id, false, entry.exact ? j.id : null);
                if (!replacePreparation) window.scrollTo(0, 0);
                loadStatus(j.id);
            });
        }
        prepare.addEventListener('click', function () {
            var entry = selection(); if (!entry || writing) return;
            stopReport();
            prepareReport(entry);
        });
        cancel.addEventListener('click', function () {
            var entry = selection(); if (!entry || !entry.preparation) return;
            stopReport();
            var cancelPath = prefix() + (isDocWork(entry.row) ? '/document-preparations/' : '/previews/') + entry.preparation + '/cancel';
            action(cancelPath, {}, function () {
                reportStatus.textContent = 'Preparation cancelled.'; prepare.hidden = !canAuthor();
            });
        });
        byId('privateReportClose').addEventListener('click', function () { showReport(false); viewURL(null); chatView.focus({ preventScroll: true }); });
        chatView.addEventListener('click', function () { showReport(false); viewURL(null); closeNavigation(); });
        function attachActiveAnalysis(prefill) {
            var entry = selection();
            var content = byId('privateAnalysisContent');
            if (!entry || !entry.row || !entry.row.id || !entry.row.latest_revision) {
                if (content) {
                    var msgEl = node('p', 'This analysis has no attachable source revision.');
                    msgEl.className = 'assistant-source-note';
                    content.prepend(msgEl);
                }
                return;
            }
            var label = entry.row.title || entry.row.label || ('Analysis · ' + String(entry.row.id).slice(0, 8));
            var expectedChat = conversation;
            assistant.contextWork(entry.row.id, entry.row.latest_revision, label, null).then(function () {
                if (disposed || conversation !== expectedChat) return;
                if (prefill) {
                    var existing = assistant.draft().trim();
                    assistant.draft(existing ? existing + '\n\n' + prefill : prefill);
                    var inp = byId('assistantInput');
                    if (inp) inp.dispatchEvent(new Event('input'));
                }
                showReport(false); viewURL(null); assistant.focus();
            }).catch(function (e) {
                if (disposed || conversation !== expectedChat) return;
                var msg = (e && e.message) || 'Could not attach this analysis to the composer.';
                if (content) {
                    var prev = content.querySelector('[data-analysis-attach-error]');
                    if (prev) prev.remove();
                    var err = node('p', msg);
                    err.className = 'assistant-error-banner';
                    err.dataset.analysisAttachError = '1';
                    err.setAttribute('role', 'status');
                    content.prepend(err);
                }
                if (byId('chatStatus')) byId('chatStatus').textContent = msg;
            });
        }
        byId('privateAnalysisBack').addEventListener('click', function () { showReport(false); viewURL(null); assistant.focus(); });
        if (byId('privateAnalysisAsk')) {
            byId('privateAnalysisAsk').addEventListener('click', function () { attachActiveAnalysis(''); });
        }
        if (byId('privateAnalysisBuildReport')) {
            byId('privateAnalysisBuildReport').addEventListener('click', function (event) {
                if (!assistant.allowRepositoryAction('build', event.currentTarget)) return;
                attachActiveAnalysis('Build an interactive visual report from this analysis with executive KPIs, key trend charts, and clear commentary.');
            });
        }
        reportView.addEventListener('click', function () { activate(active || open.keys().next().value); closeNavigation(); });
        byId('workPrevious').addEventListener('click', function () { --page; visibleWork.clear(); paintWorkSelection(); refresh(); });
        byId('workNext').addEventListener('click', function () { ++page; visibleWork.clear(); paintWorkSelection(); refresh(); });
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) { stopReport(); ++workGeneration; if (workAbort) workAbort.abort(); workAbort = null; workQueued = false; clearTimeout(workTimer); }
            else if (!disposed && conversation) { refresh(); if (!pane.hidden && active && !publication.isOpen()) activate(active); }
        });
        function restoreView(options) {
            if (options && options.revalidate && publication.isOpen()) return;
            if (String(new URL(location.href).searchParams.get('conversation')) !== String(conversation)) return;
            var sp = new URL(location.href).searchParams;
            var work = sp.get('work');
            var wantKept = sp.get('kept') === '1';
            if (!work) showReport(false);
            else if (open.has(work)) {
                var entry = open.get(work);
                var exact = sp.get('preparation');
                if (isPreviewableWork(entry.row) && (entry.kept !== wantKept || (entry.exact ? entry.preparation : null) !== exact)) {
                    reopenFromURL(visibleWork.get(work) || entry.row);
                } else {
                    activate(work, true);
                }
            } else { showReport(false); restored = false; refresh(); }
        }
        window.addEventListener('pagehide', function () { disposed = true; if (regenAbort) regenAbort.abort(); regenAbort = null; select(null); });
        window.addEventListener('pageshow', function () { disposed = false; });
        mobile.addEventListener('change', function () { root.classList.toggle('show-private-report', !pane.hidden && mobile.matches); });
        function reportContext() {
            var entry = selection();
            if (pane.hidden) {
                var wanted = new URL(location.href).searchParams.get('work');
                return !restored && wanted ? { revision: null } : null;
            }
            if (!entry || isDocWork(entry.row) || !isPreviewableWork(entry.row)) return null;
            var serial = reportGeneration, workId = entry.row.id;
            function revision() {
                if (displayed) return displayed.revision;
                return !entry.preparation && entry.row.latest_revision;
            }
            var pinned = revision();
            return { work: workId, revision: pinned, label: entry.row.title, current: function () {
                return !disposed && !document.hidden && !pane.hidden && !publication.isOpen() &&
                    serial === reportGeneration && selection() === entry && revision() === pinned;
            } };
        }
        return { select: select, refresh: refresh, restore: restoreView, syncTreeVisibility: syncTreeVisibility,
            reportContext: reportContext,
            showConversation: function () {
                publication.close(); assistant.closeAnalysis();
                if (!pane.hidden) { showReport(false); viewURL(null); }
            },
            setWorking: function (on) {
                var chatBtn = byId('privateReportChat');
                if (chatBtn) chatBtn.classList.toggle('is-working', !!on);
                if (on) overlayDismissedForTurn = false;
            },
            onReportResult: function (result) {
                if (!conversation || !result || result.kind !== 'report' || !result.work) return;
                refresh();
                var entry = open.get(result.work);
                if (!entry || entry.kept || entry.exact || !result.preparation) return;
                if (entry.preparation === result.preparation || (displayed && displayed.preparation === result.preparation)) return;
                entry.row = Object.assign({}, entry.row, {
                    candidate: result.candidate || entry.row.candidate,
                    preparation: result.preparation,
                    latest_number: result.revision_number || entry.row.latest_number,
                    preview_number: result.revision_number || entry.row.preview_number,
                    title: result.title || entry.row.title
                });
                entry.preparation = result.preparation;
                entry.freshPrepare = true;
                entry.number = result.revision_number || entry.number;
                if (active === result.work && !pane.hidden && !publication.isOpen()) {
                    byId('privateReportVersion').textContent = revisionLabel(entry);
                    loadStatus(entry.preparation);
                }
            },
            openWork: function (row) { reopen(row, false); }, openResult: function (result) {
                if (!conversation || !result.preparation || result.kind !== 'report') return;
                var row = Object.assign({}, visibleWork.get(result.work) || {}, {
                    id: result.work, candidate: result.candidate, preparation: result.preparation,
                    title: result.title || 'Report · ' + String(result.work).slice(0, 8),
                    preview_number: result.revision_number, latest_number: result.revision_number
                });
                reopen(row, false);
            } };
    };
})();
