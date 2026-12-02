    /* ── popover ────────────────────────────────────────────── */
    function dataChipHtml(d) {
        if (d.type === 'chart-point') {
            var prefix = (d.stack && d.stack.length > 1 && d.series) ? esc(d.series) + ' · ' : '';
            return '<span class="fwrv-k">POINT</span><span>' + prefix + esc(d.x) +
                ': <b>' + esc(d.value) + '</b></span>';
        }
        if (d.type === 'chart-range') {
            return '<span class="fwrv-k">RANGE</span><span>' + esc(d.x_from) +
                ' → ' + esc(d.x_to) + '</span>';
        }
        return '';
    }

    function positionPop() {
        var vw = document.documentElement.clientWidth || window.innerWidth || 800;
        var vh = document.documentElement.clientHeight || window.innerHeight || 600;
        var popW = pop.offsetWidth || 300;
        var popH = pop.offsetHeight || 200;
        var top, left;
        var anchor = pop._anchor;
        if (anchor && anchor.cx !== undefined) {
            var flip = anchor.cy > vh - popH - 24;
            top = anchor.cy + window.scrollY + (flip ? -popH - 10 : 12);
            left = anchor.cx + window.scrollX - 24;
        } else if (pop._target && pop._target.el) {
            var r = docRect(pop._target.el);
            top = r.top + r.h + 8;
            if (top + popH > window.scrollY + vh - 8) {
                top = Math.max(window.scrollY + 8, r.top - popH - 8);
            }
            left = r.left;
        } else {
            return;
        }
        var maxTop = window.scrollY + Math.max(8, vh - popH - 8);
        var maxLeft = window.scrollX + Math.max(8, vw - popW - 16);
        pop.style.top = Math.max(window.scrollY + 8, Math.min(top, maxTop)) + 'px';
        pop.style.left = Math.max(8, Math.min(left, maxLeft)) + 'px';
    }
    pop._reposition = positionPop;

    function showPop(t, cx, cy, data) {
        if (WORKSPACE) pop._workspacePending = null;
        pop._opener = document.activeElement;
        pop._data = data || null;
        if (data) {
            popData.innerHTML = dataChipHtml(data);
            popData.style.display = 'inline-flex';
            popText.placeholder = data.type === 'chart-point'
                ? 'What about this data point?' : 'What about this range?';
        } else {
            popData.style.display = 'none';
            popText.placeholder = WORKSPACE && WORKSPACE.kind === 'report'
                ? 'What context should this add to the analysis?'
                : 'What should change here?';
        }
        popText.value = '';
        pop._target = t;
        pop._anchor = (cx !== undefined) ? { cx: cx, cy: cy } : null;
        pop.style.display = 'block';
        positionPop();
        if (WORKSPACE && workspaceRecoverableText) {
            popText.value = workspaceRecoverableText;
            workspaceRecoverableText = '';
        }
        setTimeout(function () { popText.focus(); }, 30);
    }
    function hidePop(restoreFocus) {
        var opener = pop._opener;
        pop.style.display = 'none';
        pop._target = null;
        pop._anchor = null;
        pop._opener = null;
        if (restoreFocus && opener && typeof opener.focus === 'function' && opener.isConnected) {
            try { opener.focus({ preventScroll: true }); } catch (_) {}
        }
    }
    $('fwrvPopCancel').addEventListener('click', function () { hidePop(true); });
    $('fwrvPopQueue').addEventListener('click', function () { queueFromPop(false); });
    $('fwrvPopQueueSend').addEventListener('click', function () { queueFromPop(true); });
    popText.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            queueFromPop(e.ctrlKey || e.metaKey);
        }
        if (e.key === 'Escape') { e.stopPropagation(); hidePop(true); }
    });
    function queueFromPop(sendNow) {
        var text = popText.value.trim().slice(0, 2000);
        var t = pop._target;
        if (!text || !t) return;
        if (state.items.length >= 16) {
            showToast('Queue full', 'Maximum 16 items can be queued at once.');
            return;
        }
        state.items.push({
            n: state.nextN++,
            prompt: text,
            selector: t.selector,
            tag: t.tag,
            text: t.text,
            section: t.section,
            component: t.kind === 'Section' ? null : { id: t.id, kind: t.kind, title: t.title },
            data: pop._data || null
        });
        persistQueue();
        hidePop();
        // Select mode stays ON: queueing one request and immediately
        // picking the next element is the normal rhythm. Esc or the
        // toolbar toggle leaves it.
        render();
        if (sendNow) doSend(false);
    }
