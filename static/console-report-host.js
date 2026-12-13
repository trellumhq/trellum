(function () {
    'use strict';

    var root = document.querySelector('[data-console-report-host]');
    var frame = root && root.querySelector('[data-console-report-frame]');
    var status = root && root.querySelector('[data-console-report-status]');
    var catalog = document.querySelector('[data-console-catalog]');
    var shell = document.querySelector('[data-console-shell]');
    var prefix = window.PORTAL_CTX && window.PORTAL_CTX.prefix;
    if (!root || !frame || !status || !catalog || !shell || !prefix) return;

    var reportBase = prefix.replace(/\/$/, '') + '/r/';
    /* A surviving child browsing context participates in WebKit's native
       Back/Forward restoration. Keep only its markup as a template so each
       hosted report starts in a new context that history cannot overwrite. */
    var frameTemplate = frame.cloneNode(false);
    frame.remove();
    frame = null;
    var catalogPath = window.location.pathname;
    var catalogTitle = document.title;
    var catalogPageTitle = (shell.querySelector('[data-console-page-title]') || {}).textContent || '';
    window.addEventListener('trellum:catalog-committed', function () {
        catalogPath = location.pathname;
        catalogTitle = document.title;
        catalogPageTitle = (shell.querySelector('[data-console-page-title]') || {}).textContent || '';
    });
    var active = null;
    var serial = 0;
    var timeout = null;
    var scrollSavePending = false;
    var catalogContent = document.getElementById('content');
    var catalogReady = !catalogContent || catalogContent.dataset.catalogReady === 'true';
    var restoringCatalogScroll = false;
    var pendingCatalogScroll = null;
    var restoreGeneration = 0;
    var presentationStyle = document.createElement('style');
    presentationStyle.textContent = 'body.tl-console-presenting [data-console-shell],'
        + 'body.tl-console-presenting #assistantPanel,body.tl-console-presenting #assistantLauncher{display:none!important}'
        + 'body.tl-console-presenting [data-console-report-host]{inset:0!important;z-index:10001}';
    document.head.appendChild(presentationStyle);
    if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

    function saveCatalogScroll() {
        scrollSavePending = false;
        if (active || restoringCatalogScroll || pendingCatalogScroll) return;
        var state = Object.assign({}, history.state || {});
        state.tlConsoleCatalog = Object.assign({}, state.tlConsoleCatalog || {}, {
            url: window.location.pathname + window.location.search + window.location.hash,
            x: window.scrollX,
            y: window.scrollY
        });
        history.replaceState(state, '', window.location.href);
    }

    function restoreCatalogScroll(state) {
        if (state) pendingCatalogScroll = state;
        if (!pendingCatalogScroll || !catalogReady) return;
        var generation = ++restoreGeneration;
        restoringCatalogScroll = true;
        window.requestAnimationFrame(function () {
            if (generation !== restoreGeneration) return;
            var target = pendingCatalogScroll;
            if (target) window.scrollTo(target.x || 0, target.y || 0);
            window.requestAnimationFrame(function () {
                if (generation !== restoreGeneration) return;
                restoringCatalogScroll = false;
                pendingCatalogScroll = null;
            });
        });
    }

    window.addEventListener('trellum:catalog-ready', function () {
        catalogReady = true;
        restoreCatalogScroll();
    });

    /* New catalog seam: its controller announces a primary read before it starts
       so scroll restoration waits for the rows it will restore into. */
    window.addEventListener('trellum:catalog-loading', function () {
        catalogReady = false;
    });

    window.addEventListener('scroll', function () {
        if (active || restoringCatalogScroll || pendingCatalogScroll || scrollSavePending) return;
        scrollSavePending = true;
        window.requestAnimationFrame(saveCatalogScroll);
    }, { passive: true });

    function reportTarget(value) {
        var url;
        try { url = new URL(value, window.location.href); } catch (error) { return null; }
        if (url.origin !== window.location.origin || url.pathname.indexOf(reportBase) !== 0) return null;
        var rest = url.pathname.slice(reportBase.length).split('/').filter(Boolean);
        if (rest.length < 2 || !/\.html?$/i.test(rest[rest.length - 1])) return null;
        try { return { url: url, slug: decodeURIComponent(rest[0]) }; }
        catch (error) { return null; }
    }

    function canonicalUrl(url) {
        var next = new URL(url.href);
        next.searchParams.delete('_console_host');
        next.searchParams.delete('_console_host_token');
        next.searchParams.set('display', 'console');
        return next.pathname + next.search + next.hash;
    }

    function frameUrl(url, token) {
        var next = new URL(url.href);
        next.searchParams.set('display', 'focus');
        next.searchParams.set('_console_host', '1');
        next.searchParams.set('_console_host_token', token);
        return next.pathname + next.search + next.hash;
    }

    function setPageTitle(title) {
        if (window.TrellumConsoleShell && window.TrellumConsoleShell.setPageTitle) {
            window.TrellumConsoleShell.setPageTitle(title, shell);
        }
    }

    // The full heading belongs to the report inside the frame.
    function syncReportTitle() {
        var doc = frame && frame.contentDocument;
        if (doc && doc.body) {
            doc.body.classList.toggle('tl-console-title-clipped', document.body.classList.contains('tl-console-title-clipped'));
        }
    }
    window.addEventListener('tl-console-title-fit', syncReportTitle);

    // A modal in the report frame cannot cover the host's floating assistant.
    function syncReportModal(event) {
        if (frame && frame.contentDocument === event.target.ownerDocument && event.target.matches('dialog')) {
            document.body.classList.toggle('tl-console-report-modal', !!frame.contentDocument.querySelector('dialog:modal'));
        }
    }

    function notifyAssistant(report, reportDocument) {
        document.body.classList.remove('tl-console-report-modal');
        if (reportDocument) reportDocument.addEventListener('toggle', syncReportModal, true);
        window.dispatchEvent(new CustomEvent('trellum:assistant-context', {
            detail: { report: report || null, document: reportDocument || null }
        }));
    }

    function freshFrame(url, title) {
        if (frame) frame.remove();
        frame = frameTemplate.cloneNode(false);
        frame.hidden = true;
        frame.title = title;
        frame.src = url;
        root.appendChild(frame);
    }

    function showFailure() {
        if (!active) return;
        frame.hidden = true;
        status.hidden = false;
        status.textContent = '';
        var message = document.createElement('span');
        message.textContent = 'We could not open this report here.';
        var fallback = document.createElement('a');
        fallback.href = active.canonical;
        fallback.textContent = 'Open report normally';
        fallback.setAttribute('data-console-report-native', '');
        status.appendChild(message);
        status.appendChild(fallback);
    }

    function showReport(target, title, token, depth) {
        if (!active) document.dispatchEvent(new CustomEvent('trellum:catalog-hide'));
        document.body.classList.remove('tl-console-presenting');
        window.clearTimeout(timeout);
        active = {
            canonical: canonicalUrl(target.url),
            slug: target.slug,
            title: title || target.slug,
            token: token,
            depth: depth || 1
        };
        root.hidden = false;
        catalog.toggleAttribute('inert', true);
        document.body.classList.add('tl-console-report-hosting');
        status.hidden = false;
        status.textContent = 'Loading report…';
        freshFrame(frameUrl(target.url, token), active.title);
        setPageTitle(active.title);
        document.title = active.title + ' - ' + (window.PORTAL_CTX.studio.name || 'trellum');
        notifyAssistant(active.slug);
        timeout = window.setTimeout(showFailure, 10000);
    }

    function hideReport() {
        if (!active) return;
        window.clearTimeout(timeout);
        active = null;
        serial += 1;
        if (frame) frame.remove();
        frame = null;
        root.hidden = true;
        catalog.removeAttribute('inert');
        document.body.classList.remove('tl-console-report-hosting');
        document.body.classList.remove('tl-console-presenting');
        if (!catalog.hasAttribute('data-catalog-navigating')) {
            setPageTitle(catalogPageTitle); document.title = catalogTitle;
        }
        notifyAssistant(null);
        /* Listeners may announce trellum:catalog-loading synchronously, which
           defers the restoration below until the catalog is ready again. */
        document.dispatchEvent(new CustomEvent('trellum:catalog-return'));
        var state = history.state && history.state.tlConsoleCatalog;
        restoreCatalogScroll(state);
    }

    function open(value, options) {
        var target = reportTarget(value);
        if (!target) return false;
        var title = options && options.title;
        var token = 'h' + Date.now().toString(36) + (++serial).toString(36);
        if (active) {
            var depth = active.depth + 1;
            var nextReportState = Object.assign({}, history.state || {}, {
                tlConsoleReport: {
                    url: canonicalUrl(target.url), title: title || target.slug,
                    token: token, depth: depth
                }
            });
            history.pushState(nextReportState, '', canonicalUrl(target.url));
            showReport(target, title, token, depth);
            return true;
        }
        var current = Object.assign({}, history.state || {}, {
            tlConsoleCatalog: {
                url: window.location.pathname + window.location.search + window.location.hash,
                x: window.scrollX,
                y: window.scrollY
            }
        });
        history.replaceState(current, '', window.location.href);
        var reportState = Object.assign({}, history.state || {}, {
            tlConsoleReport: {
                url: canonicalUrl(target.url), title: title || target.slug,
                token: token, depth: 1
            }
        });
        delete reportState.tlConsoleCatalog;
        history.pushState(reportState, '', canonicalUrl(target.url));
        showReport(target, title, token, 1);
        return true;
    }

    function close() {
        if (active) history.go(-active.depth);
    }

    function validMessage(event) {
        return active && frame && event.origin === window.location.origin
            && event.source === frame.contentWindow
            && event.data && event.data.hostToken === active.token
            && event.data.report === active.slug;
    }

    window.addEventListener('message', function (event) {
        if (!validMessage(event)) return;
        if (event.data.type === 'trellum:presentation' && typeof event.data.presenting === 'boolean') {
            document.body.classList.toggle('tl-console-presenting', event.data.presenting);
        } else if (event.data.type === 'trellum:report-ready') {
            window.clearTimeout(timeout);
            status.hidden = true;
            frame.hidden = false;
            syncReportTitle();
            notifyAssistant(active.slug, frame.contentDocument);
        } else if (event.data.type === 'trellum:report-state') {
            var current = reportTarget(active.canonical);
            if (!current) return;
            var next = new URL(current.url.href);
            next.search = event.data.search || '';
            next.hash = event.data.hash || '';
            var nextCanon = canonicalUrl(next);
            if (event.data.push && nextCanon !== active.canonical) {
                active.canonical = nextCanon;
                active.depth = (active.depth || 1) + 1;
                var pushedState = Object.assign({}, history.state || {});
                pushedState.tlConsoleReport = Object.assign({}, pushedState.tlConsoleReport, {
                    url: active.canonical, depth: active.depth
                });
                history.pushState(pushedState, '', active.canonical);
                return;
            }
            active.canonical = nextCanon;
            var state = Object.assign({}, history.state || {});
            state.tlConsoleReport = Object.assign({}, state.tlConsoleReport, { url: active.canonical });
            history.replaceState(state, '', active.canonical);
        } else if (event.data.type === 'trellum:report-close') {
            close();
        } else if (event.data.type === 'trellum:report-open') {
            open(event.data.url, { title: event.data.title });
        } else if (event.data.type === 'trellum:report-display'
                && (event.data.display === 'focus' || event.data.display === 'monitor')) {
            var destination = new URL(active.canonical, window.location.href);
            destination.searchParams.set('display', event.data.display);
            window.location.assign(destination.pathname + destination.search + destination.hash);
        }
    });

    window.addEventListener('popstate', function (event) {
        var report = event.state && event.state.tlConsoleReport;
        if (report) {
            // Opening/closing the assistant's mobile history entry preserves
            // this report state. Do not replace a healthy iframe for it.
            if (active && report.token === active.token && report.url === active.canonical) return;
            var target = reportTarget(report.url);
            if (target) {
                var cur = active && reportTarget(active.canonical);
                if (active && cur && report.token === active.token
                        && target.url.pathname === cur.url.pathname
                        && target.url.search === cur.url.search) {
                    active.depth = report.depth || 1;
                    active.canonical = report.url;
                    if (frame && frame.contentWindow) {
                        frame.contentWindow.postMessage({ type: 'trellum:sync-hash', hash: target.url.hash }, window.location.origin);
                    }
                    return;
                }
                var token = 'h' + Date.now().toString(36) + (++serial).toString(36);
                var state = Object.assign({}, event.state);
                state.tlConsoleReport = Object.assign({}, report, { token: token });
                history.replaceState(state, '', report.url);
                showReport(target, report.title, token, report.depth);
            }
        } else {
            var catalogState = event.state && event.state.tlConsoleCatalog;
            hideReport();
            restoreCatalogScroll(catalogState);
        }
    });

    window.addEventListener('pageshow', function () {
        var catalogState = history.state && history.state.tlConsoleCatalog;
        if (catalogState && !(history.state && history.state.tlConsoleReport)) {
            restoreCatalogScroll(catalogState);
        }
    });

    document.addEventListener('click', function (event) {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey
                || event.shiftKey || event.altKey) return;
        var link = event.target.closest && event.target.closest('a[href]');
        if (!link || link.hasAttribute('download') || link.hasAttribute('data-console-report-native')) return;
        var targetName = link.getAttribute('target');
        if (targetName && targetName.toLowerCase() !== '_self') return;
        var destination = new URL(link.href, window.location.href);
        if (active && destination.origin === window.location.origin
                && destination.pathname === catalogPath) {
            event.preventDefault();
            var drawerClose = shell.querySelector('[data-console-close]');
            if (shell.classList.contains('is-open') && drawerClose) drawerClose.click();
            close();
            return;
        }
        var target = reportTarget(link.href);
        if (!target) return;
        event.preventDefault();
        open(target.url.href, { title: link.dataset.consoleReportTitle || target.slug });
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && active && frame && document.body.classList.contains('tl-console-presenting')) {
            event.preventDefault();
            frame.contentWindow.postMessage({ type: 'trellum:exit-presentation' }, window.location.origin);
        }
    });

    window.TrellumConsoleReportHost = {
        open: open,
        close: close,
        isActive: function () { return !!active; },
        contextFor: function (source) {
            if (!active || !frame || source !== frame.contentWindow) return null;
            return { token: active.token, report: active.slug };
        }
    };
}());
