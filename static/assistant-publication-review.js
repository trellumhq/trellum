/* Trusted plain-text source review. No source bytes enter browser storage. */
(function () {
    'use strict';
    function sharedUuid() {
        if (window.TrellumAssistantShared && window.TrellumAssistantShared.uuid) return window.TrellumAssistantShared.uuid();
        if (crypto.randomUUID) return crypto.randomUUID();
        var bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
        var hex = Array.from(bytes, function (value) { return value.toString(16).padStart(2, '0'); }).join('');
        return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
    }
    window.TrellumLegacyPublicationReview = function (root, hooks) {
        function el(id) { return root.querySelector('#' + id); }
        var panel = el('publicationReview'), status = el('publicationStatus'), files = el('publicationFiles');
        var confirm = el('publicationConfirm'), cancel = el('publicationCancel'), ack = el('publicationAcknowledgement');
        var audience = el('publicationAudience'), renew = el('publicationNew'), publish = el('publicationPublish');
        var publication = null, publicationError = '';
        var row, review, receipts = [], serial = 0, readAbort, writeAbort, timer, writing = false, selected = null, unavailable = false, lookup = null;
        var receiptDeadlines = [], expired = [], receiptTimer, operation = null;
        function publicationKey() { return 'trellum-publication-operation:' + hooks.prefix() + ':' + row.id; }
        function savedPublication() { try { return sessionStorage.getItem(publicationKey()); } catch (_) { return null; } }
        function rejectedPublication() { try { return sessionStorage.getItem(publicationKey() + ':rejected'); } catch (_) { return null; } }
        function publicationPath(id) { return hooks.prefix() + (row.native_import_id ? '/replacement-operations/' : '/publication-operations/') + encodeURIComponent(id); }
        var makeAvailable = el('publicationMakeAvailable'), cancelAvailability = el('publicationCancelAvailability'), openReport = el('publicationOpenReport'), availability = el('publicationAvailability');
        function availabilityControls() {
            var a = publication && publication.availability;
            makeAvailable.hidden = !a || ['ready', 'unavailable'].indexOf(a.state) < 0; makeAvailable.disabled = writing || !a || !a.eligible;
            cancelAvailability.hidden = !a || a.state !== 'accepted'; cancelAvailability.disabled = writing;
            openReport.hidden = !a || !a.report_url; if (a && a.report_url) openReport.href = a.report_url;
            availability.hidden = !a;
            if (a) {
                availability.textContent = (a.audience === 'studio' ? 'Studio audience. ' : 'Private audience. ') + 'Chat stays private. The report belongs to the studio. ' + (a.message || '');
                if (a.state === 'accepted') status.textContent = 'Making report available…';
                if (a.state === 'activated') status.textContent = 'Available in portal' + (a.hidden ? ' · Hidden, administrator access only' : a.expired ? ' · Expired, administrator access only' : '');
                if (a.state === 'payload_removed') status.textContent = 'Report version unavailable.';
                if (a.state === 'removed') status.textContent = 'Report removed.';
                if (a.state === 'refused') status.textContent = 'Report availability refused. No action was repeated.';
            }
        }
        makeAvailable.addEventListener('click', function () {
            if (makeAvailable.disabled) return;
            var id = publication.operation_id, token = publication.availability.token;
            write(publicationPath(id) + '/make-available', {action: 'make_available_in_portal', view_token: token},
                function (a) { publication.availability = a; controls(); readPublication(id); }, function () { readPublication(id); }, function () { readPublication(id); });
        });
        cancelAvailability.addEventListener('click', function () {
            var id = publication.operation_id;
            write(publicationPath(id) + '/cancel-availability', {}, function () { readPublication(id); }, function () { readPublication(id); });
        });
        function paintPublication(j) {
            publication = j;
            if (!review) el('publicationIdentity').textContent = 'Publication operation ' + j.operation_id;
            var messages = {accepted: 'Replacing the report with the reviewed repository source…', replaced: 'Report replaced. The report identity and access are preserved. No repository write was made.', needs_input: 'Replacement needs input. Source is retained.', revoked_access: 'Your access changed. Replacement is unavailable.', queued: 'Queued. Selected source remains private until the repository write.',
                checking: 'Checking exact source and repository…', publishing: 'Publishing to repository…',
                succeeded: 'In repository · not live', unconfirmed: 'Publication unconfirmed. Checking repository history without repeating the write…',
                refused: 'Publication refused. No new write will be attempted.', expired: 'Publication expired before dispatch.',
                cancelled: 'Publication canceled before dispatch. Private work is retained.'};
            if (row.native_import_id) { messages.expired = 'Replacement approval expired. Fresh import/build/review is required; source is retained.'; messages.cancelled = 'Replacement cancelled. Private source and drafts are retained.'; }
            status.textContent = messages[j.state] || 'Publication outcome unconfirmed. No write will be repeated.';
            if (j.state === 'unconfirmed' && j.reconciling === false) status.textContent = 'Publication unconfirmed. No write will be repeated.';
            if (j.cancel_requested && j.state !== 'cancelled') status.textContent += ' Stop requested; an accepted repository write cannot be undone here.';
            controls();
        }
        function readPublication(id, failures) {
            if (panel.hidden || document.hidden || writing) return;
            stopRead(); var s = serial, controller = readAbort = new AbortController();
            hooks.request(publicationPath(id), controller).then(function (j) {
                if (!current(s) || controller.signal.aborted || !publication || publication.operation_id !== id) return;
                unavailable = false; paintPublication(j);
                if (j.availability && ['ready', 'unavailable', 'accepted', 'activated'].indexOf(j.availability.state) >= 0 || ['accepted', 'queued', 'checking', 'publishing'].indexOf(j.state) >= 0 || j.state === 'unconfirmed' && j.reconciling)
                    timer = setTimeout(function () { readPublication(id); }, j.availability && j.availability.state !== 'accepted' ? 30000 : 1000);
            }).catch(function (e) {
                if (readAbort !== controller || !current(s)) return;
                // An unknown admission outcome never enables another UUID/write.
                failures = (failures || 0) + 1;
                status.textContent = failures < 5
                    ? 'Publication outcome unconfirmed. Checking the same operation; no write is repeated.'
                    : 'Publication outcome unconfirmed. No write will be repeated.';
                controls();
                // An absent operation can still be committing. Retry only reads,
                // with a bound, retaining its identity even after unavailable replies.
                if (failures < 5 || publication && publication.availability) timer = setTimeout(function () { readPublication(id, failures); }, Math.min(30000, 1000 * failures));
            });
        }
        function storageKey() { return 'trellum-review-operation:' + hooks.prefix() + ':' + row.id; }
        function remember(id) { try { sessionStorage.setItem(storageKey(), id); } catch (_) {} }
        function forget(id) { try { if (sessionStorage.getItem(storageKey()) === id) sessionStorage.removeItem(storageKey()); } catch (_) {} }
        function remembered() { try { return sessionStorage.getItem(storageKey()); } catch (_) { return null; } }
        function operationPath(id) { return hooks.prefix() + (row.native_import_id ? '/replacement-preparations/' : '/review-operations/') + encodeURIComponent(id); }
        function checking() { return operation && operation.state === 'pending'; }
        function diffHeading() {
            el('publicationDiffHeading').textContent = row && row.native_import_id ? 'Exact existing repository source · no Git write' : review && review.remote_base_verified && !checking()
                ? 'Additions at the checked repository base' : 'Provisional additions · remote base unverified';
        }
        function operationMessage(j) {
            return j.state === 'pending' ? 'Checking repository… Selected source remains private.'
                : j.state === 'done' ? 'Repository checked. Review every file and confirm repository access. Not published.'
                : j.state === 'unsupported' ? 'This repository configuration does not support the read-only check. Publication remains unavailable.'
                : j.state === 'collision' ? 'The report path already exists in the repository. Publication remains unavailable.'
                : j.state === 'cancelled' ? 'Review canceled. Private source and Chat are retained.'
                : j.state === 'stale' ? 'Review stale. Repository evidence expired or inputs changed. Review current source for a new check and confirmation.'
                : 'Repository check could not complete. Private source and earlier reviews are retained.';
        }
        function staleReasons(reasons) {
            var labels = {
                author_authority_changed: 'Your access or organization settings changed.',
                destination_or_observed_head_changed: 'The repository destination changed.',
                remote_verification_changed: 'The repository check changed or expired.',
                remote_verification_unavailable: 'The repository check changed or expired.',
                native_output_changed: 'The validated preview changed.',
                native_output_unavailable: 'The validated preview is no longer available.',
                candidate_evidence_changed: 'The report build changed.',
                candidate_evidence_unavailable: 'The report build is no longer available.',
                work_revision_changed: 'The report source changed.'
            };
            return Array.from(new Set(reasons.map(function (reason) {
                return labels[reason] || 'Review information changed.';
            }))).join(' ');
        }
        function readOperation(id) {
            if (panel.hidden || document.hidden || writing) return;
            stopRead(); var s = serial, controller = readAbort = new AbortController();
            hooks.request(operationPath(id), controller).then(function (j) {
                if (!current(s) || controller.signal.aborted || !operation || operation.operation_id !== id) return;
                operation = j; lookup = null; unavailable = false;
                if (j.state === 'cancelled') { erased(); return; }
                if ((j.state === 'done' || j.state === 'stale') && j.review_id) {
                    readStatus(null, j.review_id); return;
                }
                if (review) { review.remote_base_verified = false; clearReceipts(); ack.checked = false;
                    el('publicationEvidence').textContent = 'Repository check: ' + operationMessage(j); }
                status.textContent = operationMessage(j); diffHeading(); controls();
                if (j.state === 'pending') timer = setTimeout(function () { readOperation(id); }, 1000);
            }).catch(function (e) {
                if (readAbort !== controller || !current(s)) return;
                if (e.status === 403) { failed(e, s, function () { readOperation(id); }); return; }
                if (e.status === 404) { unavailable = true; status.textContent = 'Review operation unavailable. No request was repeated.'; controls(); return; }
                failed(e, s, function () { readOperation(id); });
            });
        }
        function path() { return hooks.prefix() + '/reviews/' + encodeURIComponent(review.id); }
        function stopRead() { clearTimeout(timer); if (readAbort) readAbort.abort(); readAbort = null; }
        function current(s) { return serial === s && !panel.hidden; }
        function clearReceipts() { receipts = []; receiptDeadlines = []; expired = []; clearTimeout(receiptTimer); }
        function controls() {
            availabilityControls();
            var replacementMode = !!(row && row.native_import_id);
            el('publicationHeading').textContent = replacementMode ? 'Review replacement' : 'Review publication';
            panel.setAttribute('aria-label', replacementMode ? 'Review replacement' : 'Review publication');
            el('publicationExplanation').textContent = replacementMode
                ? 'Review unchanged repository source and validated fresh output. Your separate approval replaces this report while preserving its identity and access. No repository write is made.'
                : 'Preview output validation and fresh repository checks are separate requirements. Both must pass before publication. Repository publication does not activate a report.';
            var confirmedFocus = document.activeElement === confirm;
            clearTimeout(receiptTimer);
            var now = Date.now(), next = null, changed = false;
            receiptDeadlines.forEach(function (deadline, i) {
                if (!deadline) return;
                if (deadline <= now) { receipts[i] = null; receiptDeadlines[i] = null; expired[i] = true; changed = true; }
                else if (next === null || deadline < next) next = deadline;
            });
            if (changed && !writing && !lookup && !unavailable && review && !review.confirmed) {
                status.textContent = 'Some file views expired. Reopen the files marked Review again before confirming.';
            }
            if (review) files.querySelectorAll('button').forEach(function (button, i) {
                var file = review.files[i];
                if (file) button.textContent = file.path + ' · ' + file.byte_count + ' bytes · SHA-256 ' + file.sha256 + (expired[i] ? ' · Review again' : '');
            });
            if (next !== null && !panel.hidden && !document.hidden) receiptTimer = setTimeout(controls, Math.max(1, next - now));
            var deadPub = !!(publication && ['cancelled', 'refused', 'expired', 'needs_input', 'revoked_access'].indexOf(publication.state) >= 0);
            var activePub = !!(publication && !deadPub);
            el('publicationSetup').hidden = activePub && !review;
            el('publicationSourceReview').hidden = activePub && !review;
            confirm.hidden = activePub || !!review && review.confirmed;
            publish.hidden = activePub && publication.state === 'succeeded' && !!publication.availability || !activePub && (!review || !review.confirmed);
            publish.disabled = writing || activePub || !!lookup || unavailable || !review || !(review.replacement ? review.replacement_eligible : review.publication_eligible);
            cancel.textContent = publication ? (row.native_import_id ? 'Cancel replacement' : 'Stop publication') : 'Cancel review';
            confirm.disabled = writing || !!lookup || !!operation && operation.state !== 'done' || unavailable || !review || review.status === 'stale' || review.confirmed || !ack.checked
                || receipts.length !== review.files.length || receipts.some(function (v) { return !v; });
            cancel.disabled = writing || !!lookup || (!publication && !review && !operation) || !!publication && (publication.cancel_requested || ['replaced', 'succeeded', 'cancelled', 'refused', 'expired', 'needs_input', 'revoked_access'].indexOf(publication.state) >= 0) || !publication && !!operation && operation.state === 'cancelled';
            publish.textContent = row && row.native_import_id ? 'Use repository source for replacement' : 'Publish to repository';
            renew.textContent = row && row.native_import_id ? 'Prepare replacement review' : 'Review current source';
            audience.disabled = !!(row && row.native_import_id) || activePub || writing || !!lookup;
            renew.disabled = activePub || writing || !!lookup || !row || !row.latest_revision || !!row.native_import_id && !row.candidate;
            if (confirmedFocus && confirm.hidden) (publish.disabled ? el('publicationClose') : publish).focus({preventScroll: true});
        }
        function clearText() { el('publicationSource').textContent = ''; el('publicationDiff').textContent = ''; }
        var legacyOpener = null;
        function close() {
            ++serial; stopRead(); if (writeAbort) writeAbort.abort(); writeAbort = null;
            panel.hidden = true; el('privateReportStatus').hidden = false;
            var tb = root.querySelector('.assistant-report-toolbar'); if (tb) tb.hidden = false;
            row = review = null; clearReceipts(); selected = null; writing = false;
            unavailable = false; lookup = null; operation = null; publication = null; publicationError = ''; ack.checked = false; files.replaceChildren(); clearText(); diffHeading();
            el('publicationFilePath').textContent = 'Selected source';
            el('publicationIdentity').textContent = el('publicationDestination').textContent = el('publicationEvidence').textContent = status.textContent = '';
            controls();
        }
        function failed(e, s, retry) {
            if (!current(s)) return;
            if (e.status >= 400 && e.status < 500 && e.status !== 429) {
                unavailable = true; lookup = null; clearReceipts(); ack.checked = false; clearText(); files.replaceChildren();
                if (review) review = {id: review.id, files: []};
                diffHeading();
                el('publicationFilePath').textContent = 'Selected source';
                el('publicationIdentity').textContent = el('publicationDestination').textContent = el('publicationEvidence').textContent = '';
                status.textContent = e.message || 'Review unavailable.'; controls(); return;
            }
            status.textContent = 'Reconnecting to review status…';
            timer = setTimeout(retry, 2000);
        }
        function paint(j) {
            var changed = !review || review.id !== j.id || review.digest !== j.digest;
            review = j; unavailable = false;
            row.latest_revision = j.latest_revision;
            if (changed) { clearReceipts(); receipts = new Array(j.files.length).fill(null); selected = null; ack.checked = false; clearText(); el('publicationFilePath').textContent = 'Selected source'; }
            audience.value = j.audience;
            if (j.replacement && j.native_import_id) row.native_import_id = j.native_import_id;
            el('publicationIdentity').textContent = 'Review ' + j.id + ' · SHA-256 ' + j.digest + ' · Expires ' + j.expires_at;
            el('publicationDestination').textContent = j.destination + ' · branch ' + j.branch + ' · ' + j.path + ' · Portal audience: ' + j.audience;
            var buildLabel = {native_preview_source_only: 'Native preview with selected source only',
                native_preview_snapshot_assisted: 'Native preview with private query snapshots'}[j.evidence.build] || j.evidence.build;
            var layoutLabel = j.evidence.layout === 'preserved_report_directory_v1' ? 'Original report directory' : j.evidence.layout;
            diffHeading();
            el('publicationEvidence').textContent = 'Build: ' + buildLabel + ' · Validation: ' + (j.native_output_validated ? 'Native output validated' : 'Native output unverified or unavailable') + ' · Layout: ' + layoutLabel + ' · Repository check: ' + (j.replacement ? 'Exact current repository source for replacement' : j.remote_base_verified ? 'Report path was unused when checked' : 'Unverified or expired');
            status.textContent = j.status === 'stale' ? 'Review stale. Review current source before confirming. ' + staleReasons(j.reasons)
                : j.confirmed ? 'Repository access confirmed by you for these exact files. ' + (j.replacement ? 'Use repository source for replacement when ready. No Git write.' : j.publication_eligible ? 'Publish when ready.' : j.publication_reason)
                : 'Review each selected file, then confirm repository access. Not published.';
            if (changed) {
                files.replaceChildren();
                j.files.forEach(function (f, i) {
                    var li = document.createElement('li'), button = document.createElement('button');
                    button.type = 'button'; button.className = 'ui-btn ghost';
                    button.textContent = f.path + ' · ' + f.byte_count + ' bytes · SHA-256 ' + f.sha256;
                    button.addEventListener('click', function () { loadFile(i); }); li.appendChild(button); files.appendChild(li);
                });
            }
            if (j.status === 'stale') { clearReceipts(); ack.checked = false; }
            if (operation && operation.state !== 'done') status.textContent = operationMessage(operation);
            if (publicationError) status.textContent = publicationError + ' ' + status.textContent;
            controls();
        }
        function schedule() { clearTimeout(timer); timer = setTimeout(function () { if (publication) readPublication(publication.operation_id); else if (operation) readOperation(operation.operation_id); else readStatus(); }, 5000); }
        function erased() {
            review = null; row.latest_review = null; if (operation) operation.state = 'cancelled'; clearReceipts(); ack.checked = false; unavailable = false;
            clearText(); files.replaceChildren(); diffHeading(); el('publicationFilePath').textContent = 'Selected source';
            el('publicationIdentity').textContent = el('publicationDestination').textContent = el('publicationEvidence').textContent = '';
            status.textContent = 'Review canceled and confirmation erased. Private work is retained.'; controls();
        }
        function awaitOutcome(pending) {
            if (++pending.attempts < 5) {
                status.textContent = 'Outcome unconfirmed. Checking saved status…';
                timer = setTimeout(function () { readWork(pending); }, 2000);
            } else {
                lookup = null; unavailable = true;
                status.textContent = 'Outcome remains unconfirmed. No request was repeated.'; controls();
            }
        }
        function readWork(mode) {
            lookup = mode || lookup || {kind: 'open', attempts: 0}; controls();
            if (panel.hidden || document.hidden || !row || writing) return;
            stopRead(); var s = serial, pending = lookup, controller = readAbort = new AbortController();
            var url = hooks.prefix() + '/work/' + encodeURIComponent(row.id) + '/review-status';
            if (pending.operation) url += '?operation=' + encodeURIComponent(pending.operation);
            else if (pending.review) url += '?review=' + encodeURIComponent(pending.review);
            hooks.request(url, controller).then(function (j) {
                if (!current(s) || controller.signal.aborted) return;
                row.latest_revision = j.latest_revision; row.latest_review = j.latest_review; row.native_import_id = j.native_import_id;
                var exactReplacement = row.native_import_id && savedPublication();
                if (exactReplacement && pending.kind !== 'publication-rejected') { publication = {operation_id: exactReplacement}; lookup = null; readPublication(exactReplacement); return; }
                if (j.replacement_operation_id && pending.kind !== 'publication-rejected') { publication = {operation_id: j.replacement_operation_id}; lookup = null; readPublication(j.replacement_operation_id); return; }
                if (!row.native_import_id && pending.kind === 'open-publication' && pending.publication) { publication = {operation_id: pending.publication}; lookup = null; readPublication(pending.publication); return; }
                if (j.publication_operation_id) {
                    publication = {operation_id: j.publication_operation_id}; lookup = null;
                    try { sessionStorage.setItem(publicationKey(), publication.operation_id); } catch (_) {}
                    readPublication(publication.operation_id); return;
                }
                if (pending.kind === 'publication-rejected') {
                    // Only a completed rejection plus an authorized read proving
                    // no operation exists can unlock a new explicit action.
                    try {
                        if (savedPublication() === pending.publication) sessionStorage.removeItem(publicationKey());
                        if (rejectedPublication() === pending.publication) sessionStorage.removeItem(publicationKey() + ':rejected');
                    } catch (_) {}
                    publication = null; lookup = null; unavailable = false;
                    publicationError = 'Publication was not queued. ' + (pending.error || 'Review the current publication requirements.');
                    if (review) readStatus(); else readWork();
                    return;
                }
                if (pending.operation) {
                    if (j.operation_ids.indexOf(pending.operation) < 0) {
                        if (pending.kind === 'rejected') {
                            // A completed rejection plus an authorized absence
                            // read lets reopening return to the earlier review.
                            // Unknown responses retain their exact identity.
                            if (remembered() === pending.operation) {
                                if (pending.previous) remember(pending.previous);
                                else forget(pending.operation);
                            }
                            lookup = null; operation = null;
                            unavailable = true; status.textContent = pending.error; controls(); return;
                        }
                        awaitOutcome(pending); return;
                    }
                    operation = {operation_id: pending.operation, state: 'pending'};
                    lookup = null; readOperation(pending.operation); return;
                }
                if (pending.kind === 'cancel' && j.review_exists === false) {
                    lookup = null; erased(); hooks.refresh(); return;
                }
                if (pending.kind === 'cancel') { awaitOutcome(pending); return; }
                var saved = remembered();
                var restored = saved || j.operation_ids[0];
                if (restored && j.operation_ids.indexOf(restored) >= 0) {
                    remember(restored); operation = {operation_id: restored, state: 'pending'};
                    lookup = null; readOperation(restored); return;
                }
                lookup = null;
                unavailable = false;
                if (saved) { status.textContent = 'Review operation unavailable. Private source is retained.'; controls(); return; }
                if (j.latest_review) { review = {id: j.latest_review, files: []}; readStatus(); }
                else { status.textContent = row.native_import_id ? (row.candidate ? 'Prepare a fresh exact repository-source replacement review.' : 'A separately authorized successful source-only build is required. Execution is unavailable by default; source remains readable in Chat.') : 'Choose the portal audience, then review the current complete source.'; controls(); }
            }).catch(function (e) { if (readAbort === controller) failed(e, s, function () { readWork(pending); }); });
        }
        function readStatus(pending, identifier) {
            if (panel.hidden || document.hidden || (!review && !identifier) || writing) return;
            stopRead(); var s = serial, controller = readAbort = new AbortController();
            var url = identifier ? hooks.prefix() + '/reviews/' + encodeURIComponent(identifier) : path();
            hooks.request(url, controller).then(function (j) {
                if (!current(s) || controller.signal.aborted) return;
                if (pending && (j.id === pending.previous || j.revision !== pending.revision || j.audience !== pending.audience)) {
                    awaitOutcome(pending); return;
                }
                lookup = null;
                if (operation && j.id !== operation.review_id) return;
                paint(j); if (!operation || operation.state === 'done' || operation.state === 'pending') schedule();
            }).catch(function (e) { if (readAbort === controller) failed(e, s, function () { readStatus(pending, identifier); }); });
        }
        function loadFile(index) {
            if (!review || writing || lookup || unavailable || document.hidden) return;
            stopRead(); var s = serial, controller = readAbort = new AbortController();
            var started = Date.now();
            selected = index; status.textContent = 'Loading exact source…';
            hooks.request(path() + '/files/' + index, controller).then(function (j) {
                if (!current(s) || controller.signal.aborted || selected !== index) return;
                el('publicationFilePath').textContent = j.path; el('publicationSource').textContent = j.source;
                el('publicationDiff').textContent = j.diff; receipts[index] = j.view_token;
                // Start before the request and allow for the signer's whole-second timestamp.
                receiptDeadlines[index] = j.view_token ? started + Math.max(0, Math.min(Number(j.view_ttl_seconds) || 0, 900) - 1) * 1000 : null;
                expired[index] = false;
                if (publication) paintPublication(publication);
                else status.textContent = review.confirmed ? 'Repository access confirmed. ' + (review.replacement ? 'Use repository source for replacement when ready. No Git write.' : review.publication_eligible ? 'Publish when ready.' : review.publication_reason) : 'Exact file displayed. Review every selected file before confirming.';
                controls(); schedule();
            }).catch(function (e) { if (readAbort === controller) failed(e, s, function () { loadFile(index); }); });
        }
        function write(url, body, success, reconcile, rejected) {
            if (writing || panel.hidden) return;
            stopRead(); writing = true; controls(); var s = serial, controller = writeAbort = new AbortController();
            status.textContent = 'Saving…';
            hooks.request(url, controller, body).then(function (j) {
                if (!current(s)) return;
                writing = false; writeAbort = null; success(j); hooks.refresh();
            }).catch(function (e) {
                if (!current(s)) return;
                writing = false; writeAbort = null;
                if (e.status >= 400 && e.status < 500 && (e.status !== 429 || rejected)) {
                    if (rejected) { rejected(e); return; }
                    failed(e, s, readStatus); controls();
                    // Expired view bindings need a fresh authorized summary and file list.
                    // Revoked authority still fails closed on this single read.
                    if (review && (e.status === 403 || e.status === 409)) timer = setTimeout(readStatus, 500);
                    return;
                }
                unavailable = true; controls(); status.textContent = 'Outcome unconfirmed. Checking saved status…';
                // Read-only recovery; never replay a confirmation or erasure.
                if (reconcile) timer = setTimeout(reconcile, 500);
            });
        }
        function create() {
            if (!row || writing) return;
            publicationError = ''; publication = null;
            try { sessionStorage.removeItem(publicationKey()); sessionStorage.removeItem(publicationKey() + ':rejected'); } catch (_) {}
            ++serial; stopRead();
            var id = sharedUuid(), previous = remembered();
            var pending = {kind: 'create', operation: id, revision: row.latest_revision, audience: audience.value, attempts: 0};
            operation = {operation_id: id, state: 'pending'}; remember(id);
            clearReceipts(); ack.checked = false; lookup = pending; diffHeading();
            var url = row.native_import_id ? hooks.prefix() + '/native-imports/' + row.native_import_id + '/review' : hooks.prefix() + '/work/' + row.id + '/review';
            var body = row.native_import_id ? {candidate: row.candidate, operation_id: id} : {revision: pending.revision, audience: pending.audience, operation_id: id};
            write(url, body, function (j) {
                operation = j; lookup = null; status.textContent = operationMessage(j); controls(); readOperation(id);
            }, function () { readWork(pending); }, function (e) {
                failed(e, serial, readStatus);
                readWork({kind: 'rejected', operation: id, previous: previous,
                    error: e.message || 'Review unavailable.', attempts: 0});
            });
        }

        function open(r) {
            var openerEl = document.activeElement;
            close(); legacyOpener = openerEl; row = r; panel.hidden = false; el('privateReportStatus').hidden = true;
            var tb = root.querySelector('.assistant-report-toolbar'); if (tb) tb.hidden = true;
            status.textContent = 'Loading review…';
            var h = el('publicationHeading'); if (h) h.focus({ preventScroll: true });
            var saved = savedPublication();
            // Resolve the server-owned work mode before choosing a status
            // adapter. Reopening a schema-4 operation never uses Git status.
            if (saved && rejectedPublication() === saved) readWork({kind: 'publication-rejected', publication: saved});
            else if (saved) readWork({kind: 'open-publication', publication: saved});
            else readWork();
        }
        publish.addEventListener('click', function () {
            if (publish.disabled) return;
            var id = sharedUuid(); publication = {operation_id: id, state: 'queued'}; publicationError = '';
            try { sessionStorage.setItem(publicationKey(), id); sessionStorage.removeItem(publicationKey() + ':rejected'); } catch (_) {}
            write(path() + (review.replacement ? '/replace' : '/publish'), {action: review.replacement ? 'use_repository_source_for_replacement' : 'publish_to_repository', operation_id: id, digest: review.digest, view_token: review.replacement ? review.replacement_token : review.publication_token},
                function (j) { paintPublication(j); readPublication(id); },
                function () { readPublication(id); }, function (e) {
                    try { sessionStorage.setItem(publicationKey() + ':rejected', id); } catch (_) {}
                    readWork({kind: 'publication-rejected', publication: id, error: e.message});
                });
        });
        renew.addEventListener('click', create);
        audience.addEventListener('change', create);
        ack.addEventListener('change', controls);
        confirm.addEventListener('click', function () {
            if (confirm.disabled) return;
            write(path() + '/confirm', { action: 'confirm_repository_access', view_token: review.view_token, files: receipts.slice() }, function (j) {
                ack.checked = false; paint(j); if (!operation || operation.state === 'done' || operation.state === 'pending') schedule();
            }, readStatus);
        });
        cancel.addEventListener('click', function () {
            if (writing) return;
            if (publication) {
                var id = publication.operation_id;
                write(publicationPath(id) + '/cancel', {}, function (j) { paintPublication(j); readPublication(id); }, function () { readPublication(id); });
                return;
            }
            if (!review && !operation) return;
            if (operation) {
                var operationId = operation.operation_id;
                write(operationPath(operationId) + '/cancel', {}, erased, function () { readOperation(operationId); });
                return;
            }
            var url = path(), id = review.id;
            write(url + '/cancel', {}, function () {
                erased();
            }, function () { readWork({kind: 'cancel', review: id, attempts: 0}); });
        });
        function closeAndRestore() {
            var target = legacyOpener;
            close(); hooks.restore();
            var fallback = root.querySelector('#publicationReviewOpen');
            var dest = target && target.isConnected && !target.closest('.assistant-work-actions') && target.getClientRects().length ? target : fallback;
            if (dest) dest.focus({ preventScroll: true });
        }
        el('publicationClose').addEventListener('click', closeAndRestore);
        panel.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && !event.defaultPrevented && !panel.hidden) { event.preventDefault(); closeAndRestore(); }
        });
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) { stopRead(); clearTimeout(receiptTimer); }
            else if (!panel.hidden) { controls(); if (lookup) readWork(); else if (publication) readPublication(publication.operation_id); else if (operation) readOperation(operation.operation_id); else readStatus(); }
        });
        return { open: open, close: close, isOpen: function () { return !panel.hidden; } };
    };

    /* Combined publication uses disclosure approval, never legacy file-view receipts. */
    window.TrellumPublicationReview = function (root, hooks) {
        var legacy = window.TrellumLegacyPublicationReview(root, hooks);
        function el(name) { return root.querySelector('#compact' + name); }
        var panel = el('Publication'), status = el('Status'), approval = el('Approval'), publish = el('Publish');
        var row, prefix, actor, generation = 0, controller, timer, busy = false, mode = 'compact', flowPoller;
        var metadata, selection, review, disclosure, preparation, flow, uncertain = false, failures = 0, resume, opener;
        var uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
        function grantIds(values) { return (values || []).map(String).sort(); }
        function key(kind) { return 'trellum-' + kind + ':' + actor + ':' + prefix + ':' + row.id; }
        function stored(kind) { try { var id = sessionStorage.getItem(key(kind)); return uuidPattern.test(id || '') ? id : null; } catch (_) { return null; } }
        function remember(kind, id) { try { sessionStorage.setItem(key(kind), id); return sessionStorage.getItem(key(kind)) === id; } catch (_) { return false; } }
        function safeURL(value) {
            if (typeof value !== 'string' || !value) return null;
            var url; try { url = new URL(value, location.href); } catch (_) { return null; }
            return url.origin === location.origin && !url.username && !url.password ? url.pathname + url.search : null;
        }
        function stop() { if (flowPoller) flowPoller.stop(); flowPoller = null; clearTimeout(timer); if (controller) controller.abort(); controller = null; }
        function accessDenied() { closeCompact(); hooks.denied(); }
        function closeGroups() { var field = el('Groups').firstElementChild; if (field && field._trellumRecipients) field._trellumRecipients.close(false); }
        function valid(g) {
            return g === generation && !panel.hidden && panel.isConnected && hooks.prefix() === prefix && root.dataset.assistantUser === actor;
        }
        function paintProgress() {
            var msg = status.textContent || '';
            var isSuccess = !!(flow && flow.live === true);
            var isBusy = !!(flow && (['queued', 'checking', 'publishing', 'activating', 'continuing'].indexOf(flow.state) >= 0
                || (flow.state === 'unconfirmed' && flow.reconciling) || uncertain))
                || (!flow && (busy || (preparation && preparation.state === 'pending') || /^Checking\b/.test(msg)));
            var isReady = !!(!flow && !isBusy && !uncertain && disclosure && disclosure.dispatch_available === true
                && safeURL(disclosure.publish_url) && msg === 'Ready for your approval.');
            var isError = !!(!isSuccess && !isBusy && !isReady && (flow || uncertain
                || /unavailable|cancelled|expired|changed|needs a fresh check|cannot keep|not set up|not ready yet|could not|refused/i.test(msg)));
            status.dataset.busy = isBusy ? 'true' : 'false';
            status.dataset.state = isSuccess ? 'success' : isBusy ? 'busy' : isReady ? 'ready' : isError ? 'error' : 'idle';
            var states = ['pending', 'pending', 'pending'];
            if (flow) {
                if (flow.live === true) states = ['done', 'done', 'done'];
                else if (flow.state === 'publishing') states = ['done', 'active', 'pending'];
                else if (flow.state === 'activating' || flow.state === 'continuing') states = ['done', 'done', 'active'];
                else if (flow.state === 'queued' || flow.state === 'checking' || (!flow.state && uncertain)) states = ['active', 'pending', 'pending'];
                else if (flow.state === 'saved') states = ['done', 'done', 'error'];
                else if (flow.state === 'unconfirmed') states = flow.repository_saved ? ['done', 'done', flow.reconciling ? 'active' : 'error'] : ['done', flow.reconciling ? 'active' : 'error', 'pending'];
                else if (flow.state === 'refused' || flow.state === 'expired' || flow.state === 'cancelled') states = flow.repository_saved ? ['done', 'done', 'error'] : ['error', 'pending', 'pending'];
            }
            var items = el('Progress').querySelectorAll('li');
            for (var i = 0; i < items.length; i++) {
                var st = states[i] || 'pending';
                items[i].dataset.stepState = st;
                if (st === 'active') items[i].setAttribute('aria-current', 'step');
                else items[i].removeAttribute('aria-current');
            }
        }
        function invalidate() { approval.checked = false; disclosure = null; el('Notice').textContent = 'Checking sharing information…'; controls(); }
        var activateBtn = panel.querySelector('#compactActivate');
        if (!activateBtn) {
            activateBtn = document.createElement('button');
            activateBtn.type = 'button'; activateBtn.id = 'compactActivate';
            activateBtn.className = 'ui-btn primary'; activateBtn.hidden = true;
            activateBtn.textContent = 'Make available in portal';
            publish.before(activateBtn);
        }
        activateBtn.addEventListener('click', function () {
            if (!flow || flow.state !== 'saved' || flow.repository_saved !== true || flow.live === true || busy) return;
            var avail = flow.availability;
            if (avail && avail.state === 'ready' && avail.eligible && avail.token) {
                var opId = flow.operation_id;
                write(prefix + '/publication-operations/' + encodeURIComponent(opId) + '/make-available',
                    { action: 'make_available_in_portal', view_token: avail.token },
                    function () { readFlow(opId); }, function () { readFlow(opId); }, function () { readFlow(opId); });
            } else {
                switchLegacy();
            }
        });
        function controls() {
            var published = flow && flow.state === 'succeeded' && flow.live === true;
            var ready = valid(generation) && !busy && !uncertain && !flow && disclosure && disclosure.dispatch_available === true && safeURL(disclosure.publish_url)
                && disclosure.approval_token && disclosure.policy && Date.parse(disclosure.expires_at) > Date.now();
            approval.disabled = !ready; publish.disabled = !ready || !approval.checked;
            publish.hidden = !!flow || uncertain;
            el('Change').disabled = !valid(generation) || busy || !!flow || uncertain || !metadata || !selection;
            panel.querySelectorAll('input[name="compactAccess"]').forEach(function (input) { input.disabled = el('Change').disabled; });
            el('Groups').inert = el('Change').disabled;
            el('Cancel').hidden = !!published || !flow && (!preparation || preparation.state !== 'pending');
            el('Cancel').disabled = busy || !!flow && (flow.cancel_requested || ['succeeded', 'saved', 'cancelled', 'refused', 'expired', 'unconfirmed'].indexOf(flow.state) >= 0);
            el('Cancel').textContent = flow ? 'Stop publishing' : 'Cancel check';
            el('CancelHelp').hidden = !!published || (!flow && !uncertain) || !!(flow && ['refused', 'expired', 'cancelled'].indexOf(flow.state) >= 0);
            var setupMissing = !flow && !uncertain && !review && !preparation && !disclosure && /not set up|unavailable|not ready yet/i.test(status.textContent || '');
            el('Form').hidden = !!flow || uncertain || setupMissing;
            el('Progress').hidden = !flow;
            if (flow) el('Check').hidden = !(flow.repository_saved === false && flow.live === false && ['refused', 'expired', 'cancelled'].indexOf(flow.state) >= 0);
            var canRetryActivate = !!(flow && flow.repository_saved === true && !flow.live && flow.state === 'saved' && !flow.cancel_requested && !busy && !uncertain);
            activateBtn.hidden = !canRetryActivate;
            activateBtn.disabled = busy;
            paintProgress();
        }
        function later(next, delay) { resume = next; clearTimeout(timer); if (!document.hidden) timer = setTimeout(next, delay || 1500); }
        // Missing optional adapters may return an HTML 404 before a JSON view exists.
        // Preserve that HTTP status without interpreting an error page as a flow.
        function probeFlow(url, requestController) {
            var deadline = setTimeout(function () { requestController.abort(); }, 15000);
            return fetch(url, {signal: requestController.signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
                headers: {'Accept': 'application/json', 'X-Trellum-Chat-Actor': actor, 'X-Trellum-Chat-Purpose': 'workspace'}}).then(function (response) {
                if (!response.ok) { var error = new Error('Publication status unavailable.'); error.status = response.status; throw error; }
                return response.json();
            }).finally(function () { clearTimeout(deadline); });
        }
        // All reads, including dependent metadata and discovery reads, share one chain.
        function read(url, success, next, missing, stale, probe) {
            resume = function () { read(url, success, next, missing, stale, probe); };
            if (panel.hidden || document.hidden || busy) return;
            stop(); var g = generation, requestController = controller = new AbortController();
            (probe ? probeFlow(url, requestController) : hooks.request(url, requestController)).then(function (j) {
                if (!valid(g) || requestController.signal.aborted || controller !== requestController) return;
                controller = null; failures = 0; success(j);
            }).catch(function (e) {
                if (!valid(g) || requestController.signal.aborted && controller !== requestController) return;
                controller = null; failures++;
                if (e.status === 404 && missing) { missing(); return; }
                if (e.status === 409 && stale) { stale(); return; }
                if (e.status === 401 || e.status === 403) {
                    accessDenied(); return;
                }
                status.textContent = flow || uncertain ? 'Publication outcome unconfirmed. Checking the same operation; no save is repeated.'
                    : 'Publishing is unavailable right now. Your report and chat are kept.';
                invalidate();
                if (failures < 5 && (!e.status || e.status === 429 || e.status >= 500 || flow || uncertain)) later(next || resume, Math.min(10000, failures * 2000));
                else { el('Check').hidden = !!flow || uncertain; controls(); }
            });
        }
        function write(url, body, done, recover, rejected) {
            if (busy || !valid(generation)) return;
            stop(); busy = true; var g = generation, requestController = controller = new AbortController(); controls();
            hooks.request(url, requestController, body).then(function (j) {
                if (!valid(g)) return; controller = null; busy = false; done(j); controls();
            }).catch(function (e) {
                if (!valid(g)) return; controller = null; busy = false;
                if (e.status === 401 || e.status === 403) { accessDenied(); return; }
                if (rejected && e.status && e.status >= 400 && e.status < 500 && e.status !== 429) {
                    rejected(e); controls(); return;
                }
                status.textContent = 'Outcome unconfirmed. Checking saved status; no action is repeated.';
                controls(); recover();
            });
        }
        function isAnalysis() { return !!(row && (row.output_kind === 'analysis_document' || (review && review.content_kind === 'analysis'))); }
        function defaultAudience() {
            if (!metadata) return null;
            return isAnalysis() ? (metadata.default_analysis_audience || metadata.default_audience) : metadata.default_audience;
        }
        function noun() { return isAnalysis() ? 'analysis' : 'report'; }
        function Noun() { return isAnalysis() ? 'Analysis' : 'Report'; }
        function renderEvidence() {
            var box = el('Evidence'), list = el('EvidenceList');
            if (!box || !list) return;
            var caps = (isAnalysis() && review && Array.isArray(review.evidence_captures)) ? review.evidence_captures : [];
            list.replaceChildren();
            if (!caps.length) { box.hidden = true; return; }
            box.hidden = false;
            caps.forEach(function (cap) {
                var li = document.createElement('li');
                if (safeURL(cap.image_url)) {
                    var img = document.createElement('img');
                    img.src = cap.image_url;
                    img.alt = cap.label || cap.stem || 'Analysis evidence';
                    img.loading = 'lazy';
                    li.appendChild(img);
                }
                var meta = document.createElement('div');
                meta.className = 'compact-evidence-meta';
                var title = document.createElement('strong');
                title.textContent = cap.label || cap.stem || 'Evidence';
                var sub = document.createElement('small');
                var ps = (cap.provenance_summary && typeof cap.provenance_summary === 'object') ? cap.provenance_summary : {};
                var parts = [];
                if (ps.badge) parts.push(ps.badge);
                if (ps.report_name) parts.push(ps.report_name);
                parts.push('evidence/' + (cap.stem || 'chart') + '.png');
                sub.textContent = parts.join(' · ');
                meta.append(title, sub);
                li.appendChild(meta);
                list.appendChild(li);
            });
        }
        function accessSummary() {
            if (!selection) return;
            var restricted = selection.audience === 'private';
            el('AccessSummary').textContent = restricted ? (selection.grants.length ? 'Restricted · ' + selection.grants.length + (selection.grants.length === 1 ? ' selected group' : ' selected groups') : 'Restricted') : 'Studio viewers';
            el('AccessDescription').textContent = restricted ? (selection.grants.length ? 'Selected groups, administrators and developers can open this ' + noun() + '. Group access follows membership.' : 'Administrators and developers can open this ' + noun() + '.') : 'Administrators, developers and viewers with full studio access can open this ' + noun() + '.';
            panel.querySelectorAll('input[name="compactAccess"]').forEach(function (input) { input.checked = input.value === selection.audience; });
            el('Groups').querySelectorAll('input[type=checkbox]').forEach(function (input) { input.checked = selection.grants.indexOf(input.value) >= 0; });
            var picker = el('Groups').firstElementChild; if (picker && picker._trellumRecipients) picker._trellumRecipients.refresh();
            el('Groups').hidden = !restricted || !metadata || metadata.can_assign_groups !== true;
        }
        function readGroups(done) {
            if (metadata.can_assign_groups !== true || metadata.selected_access_available !== true || !safeURL(metadata.groups_url)) { done(); return; }
            if (el('Groups').firstElementChild) { accessSummary(); done(); return; }
            var url = new URL(metadata.groups_url, location.href);
            selection.grants.forEach(function (id) { url.searchParams.append('selected', id); });
            // Long selected lists use the shared picker's read-only POST fallback.
            var initial = safeURL(url.href), g = generation;
            var accept = function (j) {
                if (!valid(g)) return;
                if (!Array.isArray(j.results) || !Array.isArray(j.selected) || !j.pagination || typeof j.pagination.searchable !== 'boolean') {
                    status.textContent = 'Group choices are unavailable. Your current access is kept.'; done(); return;
                }
                var field = document.createElement('div'); field.dataset.recipientPicker = ''; field.dataset.recipientMode = 'choices'; field.dataset.pickerLabel = 'Add existing groups';
                if (j.pagination.searchable) field.dataset.recipientSource = safeURL(metadata.groups_url);
                var seen = new Set();
                j.selected.concat(j.results).forEach(function (option) {
                    if (typeof option.value !== 'string' || typeof option.label !== 'string' || seen.has(option.value)) return;
                    seen.add(option.value); var label = document.createElement('label'), input = document.createElement('input');
                    input.type = 'checkbox'; input.value = option.value; input.checked = selection.grants.indexOf(option.value) >= 0;
                    label.append(input, document.createTextNode(option.label)); field.appendChild(label);
                });
                field.addEventListener('change', function (event) {
                    if (!event.target.matches('input[type=checkbox]')) return;
                    if (busy || flow || uncertain) return;
                    selection.grants = Array.from(field.querySelectorAll('input:checked'), function (input) { return input.value; }); changedAccess();
                });
                el('Groups').replaceChildren(field); if (window.TrellumRecipients) window.TrellumRecipients.init(field);
                accessSummary(); done();
            };
            if (new TextEncoder().encode(initial).length > 3000) {
                // This endpoint is explicitly a read-only choices query, not an access mutation.
                stop(); var requestController = controller = new AbortController();
                hooks.request(safeURL(metadata.groups_url), requestController, {selected: selection.grants, page: 1}).then(function (j) {
                    if (!valid(g) || requestController.signal.aborted) return; controller = null; accept(j);
                }).catch(function (e) {
                    if (!valid(g)) return;
                    controller = null;
                    if (e.status === 401 || e.status === 403) { accessDenied(); return; }
                    status.textContent = 'Group choices are unavailable. Current access is kept.'; done();
                });
            } else read(initial, accept);
        }
        function changedAccess() {
            ++generation; stop(); invalidate(); review = null; preparation = null;
            accessSummary(); prepare();
        }
        function technical() {
            el('Files').replaceChildren(); el('Source').textContent = '';
            (review.files || []).forEach(function (file, index) {
                var li = document.createElement('li');
                if (file.binary) {
                    var tag = document.createElement('span');
                    tag.className = 'compact-subtle';
                    tag.textContent = file.path + ' (binary PNG · ' + (file.byte_count || 0) + ' B)';
                    li.appendChild(tag);
                } else {
                    var button = document.createElement('button'); button.type = 'button'; button.className = 'ui-btn ghost'; button.textContent = file.path;
                    button.addEventListener('click', function () {
                        read(prefix + '/reviews/' + encodeURIComponent(review.id) + '/files/' + index, function (j) {
                            el('Source').textContent = j.source;
                        }, null, function () {
                            el('Source').textContent = 'File preview is unavailable.';
                        }, function () {
                            el('Source').textContent = 'File preview is unavailable.';
                        });
                    });
                    li.appendChild(button);
                }
                el('Files').appendChild(li);
            });
        }
        function loadDisclosure() {
            if (!review || flow || uncertain) return;
            read(prefix + '/reviews/' + encodeURIComponent(review.id) + '/disclosure', function (j) {
                var exact = j.review_id === review.id && j.digest === review.digest && j.audience && selection && j.audience.audience === selection.audience
                    && JSON.stringify(grantIds(j.audience.grants)) === JSON.stringify(grantIds(selection.grants));
                if (!exact || typeof j.notice !== 'string' || !j.notice || !j.policy || !j.approval_token) {
                    invalidate(); status.textContent = 'Sharing information changed. Check the report again before approving.'; el('Check').hidden = false; paintProgress(); return;
                }
                if (!disclosure || disclosure.digest !== j.digest || disclosure.policy !== j.policy || disclosure.notice !== j.notice || JSON.stringify(disclosure.audience) !== JSON.stringify(j.audience)) approval.checked = false;
                disclosure = j; el('Notice').textContent = j.notice;
                el('Destination').textContent = j.destination + ' · ' + j.branch + ' · ' + j.path;
                status.textContent = j.dispatch_available === true && safeURL(j.publish_url) ? 'Ready for your approval.' : (j.reason || 'Publishing is not set up yet. Your report and chat are kept.');
                if (!(Date.parse(j.expires_at) > Date.now())) { invalidate(); status.textContent = 'The report check expired. Checking again…'; prepare(); return; }
                controls(); later(checkReview, Math.min(5000, Math.max(1000, Date.parse(j.expires_at) - Date.now())));
            }, null, null, function () { invalidate(); prepare(); });
        }
        function checkReview() {
            read(prefix + '/reviews/' + encodeURIComponent(review.id), function (j) {
                if (j.status === 'stale' || j.status === 'expired' || j.latest_revision && j.latest_revision !== row.latest_revision) {
                    row.latest_revision = j.latest_revision || row.latest_revision; invalidate(); review = null; prepare(); return;
                }
                if (review.digest !== j.digest) invalidate(); review = j; loadDisclosure();
            }, null, renewReview, renewReview);
        }
        function renewReview() {
            if (flow || uncertain || busy) return;
            invalidate(); review = null;
            read(prefix + '/work/' + encodeURIComponent(row.id) + '/review-status', function (j) {
                if (j.native_import_id || j.publication_operation_id) { switchLegacy(); return; }
                row.latest_revision = j.latest_revision;
                function next() {
                    // When old access metadata was erased, start restricted;
                    // the author still approves the newly checked audience.
                    if (!selection) selection = {audience: 'private', grants: []};
                    accessSummary(); readGroups(prepare);
                }
                var previous = (j.operation_ids || [])[0];
                if (selection || !previous) { next(); return; }
                read(prefix + '/review-operations/' + encodeURIComponent(previous), function (check) {
                    if (check.audience === 'private' || check.audience === 'studio') selection = {audience: check.audience, grants: grantIds(check.audience_grants)};
                    next();
                }, null, next, next);
            });
        }
        function readPreparation(id) {
            read(prefix + '/review-operations/' + encodeURIComponent(id), function (j) {
                preparation = j;
                if (!selection && (j.audience === 'private' || j.audience === 'studio')) {
                    selection = {audience: j.audience, grants: grantIds(j.audience_grants)}; accessSummary();
                }
                if (j.state === 'done' && j.review_id) { loadReview(j.review_id); return; }
                status.textContent = j.state === 'pending' ? 'Checking the report and its destination…'
                    : j.state === 'cancelled' ? 'Check cancelled. Your report and chat are kept.'
                    : j.state === 'collision' ? 'The report path already exists in the repository. Publishing cannot continue.'
                    : j.state === 'unsupported' ? 'This report configuration is not supported for automatic publishing.'
                    : 'The report needs a fresh check before publishing. Your work is kept.';
                controls();
                if (j.state === 'pending') {
                    if (selection) readGroups(function () { later(function () { readPreparation(id); }); });
                    else later(function () { readPreparation(id); });
                } else {
                    if (selection) readGroups(function () {});
                    el('Check').hidden = false;
                }
            }, null, function () {
                try { if (sessionStorage.getItem(key('compact-review')) === id) sessionStorage.removeItem(key('compact-review')); } catch (_) {}
                preparation = null;
                renewReview();
            });
        }
        function loadReview(id) {
            read(prefix + '/reviews/' + encodeURIComponent(id), function (j) {
                if (j.replacement || j.confirmed) { switchLegacy(); return; }
                review = j;
                if (!selection) selection = {audience: j.audience, grants: grantIds(j.audience_grants)};
                accessSummary(); technical(); renderEvidence();
                if (j.status === 'stale' || j.status === 'expired' || j.latest_revision && j.latest_revision !== j.revision) {
                    row.latest_revision = j.latest_revision || row.latest_revision; prepare(); return;
                }
                readGroups(loadDisclosure);
            }, null, renewReview, renewReview);
        }
        function prepare() {
            if (!metadata || !selection || busy || flow || uncertain) return;
            invalidate(); el('Check').hidden = true;
            if (!row.latest_revision) { status.textContent = 'Create a report before publishing.'; paintProgress(); return; }
            var id = sharedUuid(); remember('compact-review', id); preparation = {operation_id: id, state: 'pending'};
            status.textContent = 'Checking the report and its destination…';
            write(prefix + '/work/' + encodeURIComponent(row.id) + '/review', {revision: row.latest_revision, audience: {audience: selection.audience, grants: selection.audience === 'private' ? selection.grants : []}, operation_id: id}, function (j) {
                preparation = j; readPreparation(id);
            }, function () { readPreparation(id); }, function (e) {
                try { if (sessionStorage.getItem(key('compact-review')) === id) sessionStorage.removeItem(key('compact-review')); } catch (_) {}
                preparation = null;
                status.textContent = e.message || 'The report could not be checked.';
                el('Notice').textContent = status.textContent;
                el('Check').hidden = false;
            });
        }
        function paintFlow(j) {
            flow = j; uncertain = false; invalidate();
            var availMsg = (!j.cancel_requested && j.availability && j.availability.message && j.availability.message !== 'The saved report is not available in the portal.') ? (' ' + j.availability.message) : '';
            var labels = {queued: 'Waiting to publish…', checking: 'Checking the ' + noun() + ' and its destination…', publishing: 'Saving ' + noun() + ' files…', activating: 'Making the ' + noun() + ' available in the portal…', saved: 'Saved, but not available in the portal.' + availMsg, unconfirmed: 'Publication outcome unconfirmed. No save will be repeated.', refused: 'Publishing could not continue. Your ' + noun() + ' and chat are kept.', expired: 'The publication check expired. Your ' + noun() + ' and chat are kept.', cancelled: 'Publishing stopped. Already-saved files cannot be undone here.'};
            status.textContent = j.live === true ? (Noun() + ' published') : j.repository_saved === true && ['queued', 'checking', 'publishing', 'activating'].indexOf(j.state) < 0 ? ('Saved, but not available in the portal.' + availMsg) : labels[j.state] || 'Publication outcome unconfirmed. No save will be repeated.';
            if (j.cancel_requested && j.state !== 'cancelled') status.textContent += ' Stop requested; already-saved files cannot be undone.';
            var reportURL = j.live === true && j.availability && safeURL(j.availability.report_url);
            el('Open').hidden = !reportURL;
            el('Open').className = 'ui-btn ' + (reportURL ? 'primary' : 'ghost');
            publish.className = 'ui-btn ' + (reportURL ? 'ghost' : 'primary');
            if (reportURL) el('Open').href = reportURL;
            controls();
            if (!flowPoller && (['queued', 'checking', 'publishing', 'activating'].indexOf(j.state) >= 0 || j.state === 'unconfirmed' && j.reconciling)) later(function () { readFlow(j.operation_id); });
        }
        function readFlow(id) {
            resume = function () { readFlow(id); };
            if (document.hidden || panel.hidden || busy) return;
            stop(); var g = generation, failedReads = 0;
            flowPoller = window.TrellumActions.createPoller({
                intervalMs: 1500, maxIntervalMs: 10000, timeoutMs: 15000,
                isCurrent: function () { return valid(g) && !document.hidden; },
                read: function (context) {
                    var requestController = new AbortController();
                    function abort() { requestController.abort(); }
                    context.signal.addEventListener('abort', abort, {once: true});
                    if (context.signal.aborted) abort();
                    return hooks.request(prefix + '/publication-flows/' + encodeURIComponent(id), requestController).then(function (j) {
                        if (j.operation_id !== id) throw new Error('Publication outcome unconfirmed.'); return j;
                    }).finally(function () { context.signal.removeEventListener('abort', abort); });
                },
                onStatus: function (j) { failedReads = 0; remember('compact-publication', id); paintFlow(j); },
                isTerminal: function (j) { return ['queued', 'checking', 'publishing', 'activating'].indexOf(j.state) < 0 && !(j.state === 'unconfirmed' && j.reconciling); },
                onError: function (error) {
                    if (error.status === 401 || error.status === 403) { accessDenied(); return; }
                    invalidate(); status.textContent = 'Publication outcome unconfirmed. Checking the same operation; no save is repeated.';
                    if (++failedReads >= 5) {
                        flowPoller.stop();
                        uncertain = false;
                        if (error.status === 404) {
                            try { if (sessionStorage.getItem(key('compact-publication')) === id) sessionStorage.removeItem(key('compact-publication')); } catch (_) {}
                        }
                        if (flow && ['queued', 'checking', 'publishing', 'activating', 'continuing'].indexOf(flow.state) >= 0) {
                            flow = Object.assign({}, flow, { state: 'unconfirmed', reconciling: false });
                        }
                        status.textContent = 'Publication outcome unconfirmed. Close and reopen to check; no save will be repeated.';
                        controls();
                        return;
                    }
                    paintProgress();
                }
            });
            flowPoller.start();
        }
        function switchLegacy() { var value = row; closeCompact(); hooks.reset(); mode = 'legacy'; legacy.open(value); }
        function discovery() {
            var saved = stored('compact-publication');
            if (saved) { flow = {operation_id: saved}; uncertain = true; controls(); readFlow(saved); return; }
            function workStatus(combinedAvailable) {
                read(prefix + '/work/' + encodeURIComponent(row.id) + '/review-status', function (work) {
                    if (work.native_import_id || work.publication_operation_id) { switchLegacy(); return; }
                    row.latest_revision = work.latest_revision;
                    if (!combinedAvailable) {
                        if (work.latest_review) { switchLegacy(); return; }
                        status.textContent = 'Publishing is not set up yet. Your report and chat are kept.'; invalidate(); return;
                    }
                    read(prefix + '/publication-access', function (j) {
                        metadata = j;
                        el('GroupHelp').textContent = j.can_assign_groups === true ? (j.selected_access_available === true ? 'Group access follows membership. Administrators and developers retain access.' : j.unavailable_reason || 'Ask a studio administrator to set up eligible groups.') : '';
                        // Only server-authorized metadata supplies setup guidance; no inferred management link.
                        if (work.latest_review) loadReview(work.latest_review);
                        else {
                            var pending = stored('compact-review') || (work.operation_ids || [])[0];
                            if (pending) { preparation = {operation_id: pending, state: 'pending'}; readPreparation(pending); }
                            else {
                                var initAud = defaultAudience();
                                if (initAud !== 'private' && initAud !== 'studio') { status.textContent = 'Studio access is unavailable. Your work is kept.'; paintProgress(); return; }
                                selection = {audience: initAud, grants: []}; accessSummary(); readGroups(prepare);
                            }
                        }
                    });
                });
            }
            // Combined discovery wins over its underlying legacy Git operation.
            // A missing adapter still permits old Git-only history, never a new write.
            read(prefix + '/work/' + encodeURIComponent(row.id) + '/publication-flow', function (j) {
                if (j.operation && uuidPattern.test(j.operation.operation_id || '')) { remember('compact-publication', j.operation.operation_id); paintFlow(j.operation); readFlow(j.operation.operation_id); return; }
                workStatus(true);
            }, null, function () { workStatus(false); }, null, true);
        }
        function closeCompact() {
            ++generation; stop(); panel.hidden = true; busy = false; resume = null;
            var rs = root.querySelector('#privateReportStatus'); if (rs) rs.hidden = false;
            closeGroups();
            metadata = selection = review = disclosure = preparation = flow = null; uncertain = false; failures = 0;
            approval.checked = false; el('Source').textContent = ''; el('Files').replaceChildren(); el('Groups').replaceChildren();
            if (el('Evidence')) el('Evidence').hidden = true;
            if (el('EvidenceList')) el('EvidenceList').replaceChildren();
            delete status.dataset.busy; delete status.dataset.state;
            el('Progress').querySelectorAll('li').forEach(function (li) { delete li.dataset.stepState; li.removeAttribute('aria-current'); });
        }
        function close() { legacy.close(); closeCompact(); }
        function open(value) {
            close(); opener = document.activeElement;
            if (value.native_import_id) { hooks.reset(); mode = 'legacy'; legacy.open(value); return; }
            mode = 'compact'; row = value; prefix = hooks.prefix(); actor = root.dataset.assistantUser;
            panel.hidden = false; root.querySelector('#privateReportStatus').hidden = true;
            hooks.pause();
            var analysis = isAnalysis();
            el('Heading').textContent = analysis ? 'Publish analysis' : 'Publish report';
            var subtitle = panel.querySelector(':scope > p.compact-subtle');
            if (subtitle) subtitle.textContent = analysis ? 'Make this analysis available in your studio.' : 'Make this report available in your studio.';
            var noticeHeading = panel.querySelector('.compact-notice > strong');
            if (noticeHeading) noticeHeading.textContent = analysis ? 'Analysis files are also saved to the repository' : 'Report files are also saved to the repository';
            var approvalSpan = approval.parentElement && approval.parentElement.querySelector('span');
            if (approvalSpan) approvalSpan.textContent = analysis ? 'I approve sharing this analysis and its saved files.' : 'I approve sharing this report and its saved files.';
            var stepItems = el('Progress').querySelectorAll('li');
            if (stepItems.length >= 2) {
                stepItems[0].textContent = analysis ? 'Check the analysis' : 'Check the report';
                stepItems[1].textContent = analysis ? 'Save analysis files' : 'Save report files';
            }
            el('Open').textContent = analysis ? 'Open analysis' : 'Open report';
            el('Publish').textContent = analysis ? 'Publish analysis' : 'Publish report';
            el('Check').textContent = analysis ? 'Check analysis again' : 'Check report again';
            el('Back').textContent = analysis ? 'Back to analysis' : 'Back to report';
            if (el('Evidence')) el('Evidence').hidden = true;
            el('ReportName').textContent = value.title || value.label || value.name || (analysis ? 'Analysis draft' : 'Report draft');
            el('Studio').textContent = root.dataset.publicationStudio + (analysis ? ' · Analyses' : ' · Reports');
            el('Technical').open = false; el('AccessOptions').hidden = true; el('Change').setAttribute('aria-expanded', 'false');
            el('AccessSummary').textContent = 'Loading access…'; el('AccessDescription').textContent = ''; el('Notice').textContent = 'Checking sharing information…';
            el('Destination').textContent = ''; el('Check').hidden = true; el('Open').hidden = true;
            status.textContent = analysis ? 'Checking the analysis…' : 'Checking the report…'; controls(); el('Heading').focus({preventScroll: true}); discovery();
        }
        el('Change').addEventListener('click', function () { var expanded = el('AccessOptions').hidden; if (!expanded) closeGroups(); el('AccessOptions').hidden = !expanded; el('Change').setAttribute('aria-expanded', String(expanded)); });
        panel.querySelectorAll('input[name="compactAccess"]').forEach(function (input) { input.addEventListener('change', function () { selection.audience = input.value; if (input.value === 'studio') selection.grants = []; changedAccess(); }); });
        approval.addEventListener('change', controls);
        el('Check').addEventListener('click', function () {
            if (flow) {
                if (busy || uncertain || flow.repository_saved !== false || flow.live !== false || ['refused', 'expired', 'cancelled'].indexOf(flow.state) < 0) return;
                var previous = flow;
                ++generation; stop(); invalidate();
                function renewFromExpired() {
                    try { sessionStorage.removeItem(key('compact-publication')); } catch (_) {}
                    flow = null; review = null; preparation = null; el('Groups').replaceChildren();
                    if (metadata) { renewReview(); return; }
                    read(prefix + '/publication-access', function (access) {
                        metadata = access; renewReview();
                    });
                }
                if (!previous.review_id) { renewFromExpired(); return; }
                read(prefix + '/reviews/' + encodeURIComponent(previous.review_id), function (j) {
                    if (j.replacement) return;
                    selection = {audience: j.audience, grants: grantIds(j.audience_grants)};
                    row.latest_revision = j.latest_revision || j.revision;
                    read(prefix + '/publication-access', function (access) {
                        metadata = access;
                        try { sessionStorage.removeItem(key('compact-publication')); } catch (_) {}
                        flow = null; review = null; preparation = null; el('Groups').replaceChildren();
                        accessSummary(); readGroups(prepare);
                    });
                }, null, renewFromExpired, renewFromExpired);
            } else if (metadata && selection) prepare(); else discovery();
        });
        publish.addEventListener('click', function () {
            controls(); if (publish.disabled) return;
            var approved = disclosure, id = sharedUuid();
            if (!remember('compact-publication', id)) { invalidate(); status.textContent = 'This browser cannot keep publication status. Allow site storage before publishing.'; paintProgress(); return; }
            flow = {operation_id: id, state: 'queued'}; uncertain = true; approval.checked = false;
            status.textContent = 'Starting publication…'; controls();
            write(safeURL(approved.publish_url), {operation_id: id, approval_token: approved.approval_token, acknowledged: true, policy: approved.policy}, function (j) {
                if (j.operation_id !== id) { readFlow(id); return; } paintFlow(j); readFlow(id);
            }, function () { readFlow(id); }, function (e) {
                try { if (sessionStorage.getItem(key('compact-publication')) === id) sessionStorage.removeItem(key('compact-publication')); } catch (_) {}
                flow = null; uncertain = false;
                status.textContent = e.message || 'Publishing could not start.';
                el('Check').hidden = false;
            });
        });
        el('Cancel').addEventListener('click', function () {
            if (el('Cancel').disabled || !valid(generation)) return;
            if (flow) { var id = flow.operation_id; write(prefix + '/publication-flows/' + encodeURIComponent(id) + '/cancel', {}, paintFlow, function () { readFlow(id); }); }
            else if (preparation) { var check = preparation.operation_id; write(prefix + '/review-operations/' + encodeURIComponent(check) + '/cancel', {}, function () { try { if (sessionStorage.getItem(key('compact-review')) === check) sessionStorage.removeItem(key('compact-review')); } catch (_) {} invalidate(); preparation = null; status.textContent = 'Check cancelled. Your report and chat are kept.'; el('Check').hidden = false; paintProgress(); }, function () { readPreparation(check); }); }
        });
        el('Back').addEventListener('click', function () {
            closeCompact(); root.querySelector('#privateReportStatus').hidden = false; hooks.restore(true);
            var target = opener && opener.isConnected && !opener.closest('.assistant-work-actions') && opener.getClientRects().length ? opener : root.querySelector('#publicationReviewOpen');
            if (target) target.focus({preventScroll: true});
        });
        panel.addEventListener('keydown', function (event) { if (event.key === 'Escape' && !event.defaultPrevented) { event.preventDefault(); el('Back').click(); } });
        document.addEventListener('visibilitychange', function () {
            if (mode !== 'compact' || panel.hidden) return;
            if (document.hidden) { stop(); closeGroups(); approval.checked = false; controls(); }
            else if (!busy && resume) resume();
        });
        return {open: open, close: close, isOpen: function () { return mode === 'legacy' ? legacy.isOpen() : !panel.hidden; }};
    };
})();
