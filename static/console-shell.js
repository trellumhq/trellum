/* Shared navigation timing. Content stays mounted until the destination is ready.
   Hidden documents own no feedback timers; returning resumes from wall-clock time. */
(function () {
    'use strict';
    function start(options) {
        var root = options.root, previousBusy = root && root.getAttribute('aria-busy');
        var started = options.startedAt || Date.now(), shown = options.shownAt || 0;
        var panel = null, timer = null, disposed = false, finishing = false, resolveReady = null, finishPromise = null;
        if (root) root.setAttribute('aria-busy', 'true');
        function show() {
            if (panel || disposed) return;
            var shell = document.querySelector('[data-console-shell]');
            if (!shell) return;
            panel = document.createElement('section');
            panel.className = 'tl-console-loading-feedback';
            panel.dataset.consoleLoading = '';
            if (options.native) panel.dataset.consoleNativePending = '';
            var status = document.createElement('span'); status.setAttribute('role', 'status');
            status.textContent = 'Loading ' + options.label + '…'; panel.append(status);
            if (options.cancel) {
                var button = document.createElement('button'); button.type = 'button';
                button.className = 'ui-btn ghost'; button.textContent = 'Cancel loading';
                button.addEventListener('click', options.cancel); panel.append(button);
            }
            shell.append(panel);
            if (!shown) { shown = Date.now(); if (options.onShow) options.onShow(shown); }
        }
        function dispose() {
            if (disposed) return;
            disposed = true; clearTimeout(timer);
            document.removeEventListener('visibilitychange', schedule);
            if (options.signal) options.signal.removeEventListener('abort', dispose);
            if (panel) panel.remove();
            if (root) {
                if (previousBusy === null) root.removeAttribute('aria-busy');
                else root.setAttribute('aria-busy', previousBusy);
            }
            if (resolveReady) resolveReady();
        }
        function schedule() {
            clearTimeout(timer);
            if (disposed || document.hidden) return;
            if (finishing) {
                var remaining = shown ? Math.max(0, shown + 500 - Date.now()) : 0;
                if (remaining) timer = setTimeout(schedule, remaining);
                else if (resolveReady) { var done = resolveReady; resolveReady = null; done(); }
            } else {
                var delay = Math.max(0, started + 150 - Date.now());
                if (shown || !delay) show(); else timer = setTimeout(schedule, delay);
            }
        }
        document.addEventListener('visibilitychange', schedule);
        if (options.signal) options.signal.addEventListener('abort', dispose, { once: true });
        schedule();
        function finish() {
            if (finishPromise) return finishPromise;
            finishing = true;
            finishPromise = new Promise(function (resolve) { resolveReady = resolve; if (disposed) resolve(); else schedule(); });
            return finishPromise;
        }
        return {
            // Mounting primary content may discover further readiness work. A fast
            // response must leave the delayed indicator armed until that work settles.
            beforeCommit: function () { return shown ? finish() : Promise.resolve(); },
            finish: finish,
            dispose: dispose,
            message: function (text) { if (panel) panel.querySelector('[role=status]').textContent = text; }
        };
    }
    window.TrellumNavigationFeedback = { start: start };
}());

(function () {
    'use strict';

    var desktop = window.matchMedia('(min-width: 1024px)');
    var dark = window.matchMedia('(prefers-color-scheme: dark)');

    function stored(key) {
        try { return localStorage.getItem(key); } catch (e) { return null; }
    }

    function focusable(root) {
        return Array.prototype.filter.call(root.querySelectorAll(
            'a[href], button:not([disabled]), summary, input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
        ), function (el) { return el.getClientRects().length > 0; });
    }

    function themeFor(root) {
        var preference = stored('mgmt-theme');
        var mode = preference === 'light' || preference === 'dark' ? preference
            : preference === 'auto' ? 'auto' : root.dataset.consoleDefaultMode;
        return mode === 'light' || mode === 'dark' ? mode : (dark.matches ? 'dark' : 'light');
    }

    // If even two lines cannot hold the name, retain the full heading in the page.
    function checkTitleFit(node) {
        if (!node.isConnected) return;
        var clipped = node.scrollHeight > node.clientHeight + 1 || node.scrollWidth > node.clientWidth + 1;
        if (document.body.classList.contains('tl-console-title-clipped') === clipped) return;
        document.body.classList.toggle('tl-console-title-clipped', clipped);
        window.dispatchEvent(new Event('tl-console-title-fit'));
    }

    function setPageTitle(title, root) {
        root = root || document.querySelector('[data-console-shell]');
        var node = root && root.querySelector('[data-console-page-title]');
        title = title == null ? '' : String(title).trim();
        if (node && node.textContent !== title) {
            node.textContent = title;
            requestAnimationFrame(function () { checkTitleFit(node); });
        }
        document.body.classList.toggle('tl-console-title-known', !!title);
    }

    function setTheme(preference, root) {
        if (preference) {
            try { localStorage.setItem('mgmt-theme', preference); } catch (e) {}
        }
        root = root || document.querySelector('[data-console-shell]');
        if (!root) return;
        var mode = themeFor(root);
        root.dataset.consoleTheme = mode;
        if (document.body.classList.contains('mgmt')) document.documentElement.dataset.theme = mode;
        root.dispatchEvent(new CustomEvent('tl-console-theme-change', {
            bubbles: true, detail: { preference: stored('mgmt-theme') || 'default', mode: mode }
        }));
    }

    /* Safe before append: mounted report shells can resolve their console
       palette and saved width before the browser paints the new subtree. */
    function prepare(root) {
        if (!root) return root;
        root.dataset.consoleTheme = themeFor(root);
        root.classList.toggle('is-collapsed', desktop.matches && stored('tl-console-collapsed') === '1');
        root.dataset.consoleReady = 'false';
        var title = root.querySelector('[data-console-page-title]');
        if (title) setPageTitle(title.textContent, root);
        return root;
    }

    function updateHealth(root, summary) {
        var alert = root && root.querySelector('[data-console-health-alert]');
        if (!alert) return;
        var status = summary && summary.status;
        var text = alert.querySelector('[data-console-health-message]');
        if (status === 'ok') {
            alert.hidden = true;
            alert.dataset.healthStatus = 'ok';
            alert.title = '';
            alert.setAttribute('aria-label', 'System health');
            if (text) text.textContent = '';
            return;
        }
        var message = summary && summary.message || 'System health unavailable';
        var detail = summary && summary.detail || 'Open System health for details';
        alert.hidden = false;
        alert.dataset.healthStatus = status === 'error' ? 'error' : 'unknown';
        alert.title = detail;
        alert.setAttribute('aria-label', message + '. ' + detail);
        if (text) text.textContent = message;
    }

    var healthGeneration = 0, healthController = null;
    function stopHealthPolling() {
        healthGeneration++;
        clearInterval(window.__trellumHealthTimer); window.__trellumHealthTimer = null;
        if (healthController) healthController.abort();
    }
    function pollHealth() {
        if (window.__trellumHealthInFlight) return window.__trellumHealthInFlight;
        var root = document.querySelector('[data-console-shell][data-console-health-url]');
        if (!root || document.hidden) return Promise.resolve();
        var controller = new AbortController();
        healthController = controller;
        var generation = healthGeneration;
        var timeout = window.setTimeout(function () { controller.abort(); }, 10000);
        window.__trellumHealthInFlight = fetch(root.dataset.consoleHealthUrl, {
            credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
            headers: { Accept: 'application/json' }
        }).then(function (response) {
            if (!response.ok) throw new Error('health request failed');
            return response.json();
        }).then(function (summary) {
            if (generation === healthGeneration && root === document.querySelector('[data-console-shell]') && !controller.signal.aborted) updateHealth(root, summary);
        }).catch(function () {
            if (generation === healthGeneration && root === document.querySelector('[data-console-shell]') && !controller.signal.aborted) updateHealth(root, {
                status: 'unknown', message: 'System health unavailable',
                detail: 'Open System health for details'
            });
        }).finally(function () {
            window.clearTimeout(timeout);
            window.__trellumHealthInFlight = null;
            if (healthController === controller) healthController = null;
        });
        return window.__trellumHealthInFlight;
    }

    function startHealthPolling(root) {
        if (!root.dataset.consoleHealthUrl || window.__trellumHealthTimer || document.hidden) return;
        window.__trellumHealthTimer = window.setInterval(pollHealth, 30000);
        if (!window.__trellumHealthLifecycle) {
            window.__trellumHealthLifecycle = true;
            document.addEventListener('visibilitychange', function () {
                if (document.hidden) stopHealthPolling();
                else { var current = document.querySelector('[data-console-shell]'); if (current) startHealthPolling(current); }
            });
            window.addEventListener('pagehide', stopHealthPolling);
            window.addEventListener('pageshow', function () { var current = document.querySelector('[data-console-shell]'); if (current) startHealthPolling(current); });
        }
    }


    var jumpSerial = 0;

    function scopeLink(menu, item, href) {
        var link = document.createElement('a');
        link.href = href; link.textContent = item.label;
        var caption = item.hint && menu.hasAttribute('data-console-jump-menu') ? item.hint : menu.dataset.scopeDetail;
        if (caption) {
            var detail = document.createElement('span'); detail.textContent = caption; link.appendChild(detail);
        }
        if (menu.hasAttribute('data-console-jump-menu')) {
            /* The report host reads this for the title it shows while a report opens. */
            link.dataset.consoleReportTitle = item.label;
            link.id = 'consoleJump' + (++jumpSerial);
        }
        return link;
    }

    /* Instant client-side filtering of the links a menu already holds. */
    function filterScopeMenu(menu, input) {
        var query = input.value.trim().toLocaleLowerCase();
        var shown = 0;
        menu.querySelectorAll('a:not([data-scope-result])').forEach(function (link) {
            link.hidden = query && link.textContent.trim().toLocaleLowerCase().indexOf(query) === -1;
            if (!link.hidden) shown++;
        });
        var empty = menu.querySelector('.tl-console-scope-empty');
        if (empty) empty.hidden = shown > 0 || !!menu._jumpFailed || !!(menu.querySelector('[data-jump-loading]:not([hidden])'));
        if (menu.dataset.scopeSource) searchScopes(menu, input, empty, shown);
        return shown;
    }

    /* Long lists render a short preview; typing searches every choice on the
       server. One request is in flight at a time and the visitor never has to
       ask for a retry or turn a page. */
    function searchScopes(menu, input, empty, localShown) {
        clearTimeout(menu._scopeTimer);
        if (menu._scopeController) menu._scopeController.abort();
        menu.querySelectorAll('a[data-scope-result]').forEach(function (link) { link.remove(); });
        var hint = menu.querySelector('[data-scope-hint]');
        var defaultHint = menu._scopeHint || (hint && hint.textContent) || '';
        menu._scopeHint = defaultHint;
        var query = input.value.trim();
        if (!query) { if (hint) { hint.textContent = defaultHint; hint.hidden = false; } return; }
        var token = (menu._scopeToken || 0) + 1;
        menu._scopeToken = token;
        function attempt(count) {
            var controller = new AbortController();
            menu._scopeController = controller;
            var url = new URL(menu.dataset.scopeSource, location.href);
            url.searchParams.set('q', query); url.searchParams.set('page', '1');
            var timeout = window.setTimeout(function () { controller.abort(); }, 10000);
            fetch(url, {credentials: 'same-origin', signal: controller.signal, headers: {Accept: 'application/json'}}).then(function (response) {
                if (!response.ok) throw new Error('scope search failed');
                return response.json();
            }).then(function (data) {
                if (token !== menu._scopeToken || !Array.isArray(data.results)) return;
                var known = {};
                menu.querySelectorAll('a').forEach(function (link) { known[link.getAttribute('href')] = link; });
                var anchor = hint || null, added = 0;
                data.results.forEach(function (item) {
                    var href = item.href || menu.dataset.scopeLink.replace('{}', encodeURIComponent(item.value));
                    if (known[href]) { known[href].hidden = false; added++; return; }
                    var link = scopeLink(menu, item, href);
                    link.dataset.scopeResult = '';
                    menu.insertBefore(link, anchor); added++;
                });
                if (empty) empty.hidden = localShown + added > 0 || data.results.length > 0;
                if (hint) { hint.textContent = defaultHint; hint.hidden = !(data.pagination && data.pagination.has_next); }
                menu.dispatchEvent(new CustomEvent('tl-scope-updated'));
            }).catch(function () {
                if (token !== menu._scopeToken) return;
                if (count < 1) { menu._scopeTimer = window.setTimeout(function () { attempt(count + 1); }, 1200); return; }
                if (hint) { hint.textContent = 'Could not search right now. Keep typing to try again.'; hint.hidden = false; }
            }).finally(function () { window.clearTimeout(timeout); });
        }
        if (hint) hint.hidden = true;
        menu._scopeTimer = window.setTimeout(function () { attempt(0); }, 250);
    }

    function init(root) {
        if (!root || root.dataset.consoleInitialized) return;
        prepare(root);
        startHealthPolling(root);
        root.dataset.consoleInitialized = 'true';
        var body = document.body;
        var sidebar = root.querySelector('.tl-console-sidebar');
        var navScroller = root.querySelector('.tl-console-nav');
        var scrollKeyPrefix = root.dataset.consoleContext && 'tl-console-sidebar:' + root.dataset.consoleContext + ':';
        var toggle = root.querySelector('[data-console-toggle]');
        var collapse = root.querySelector('[data-console-collapse]');
        var backdrop = root.querySelector('[data-console-backdrop]');
        var close = root.querySelector('[data-console-close]');
        var jump = root.querySelector('[data-console-jump]');
        var jumpMenu = jump && jump.querySelector('[data-console-jump-menu]');
        var jumpInput = jumpMenu && jumpMenu.querySelector('.tl-console-scope-filter');
        var inertTargets = document.querySelectorAll('[data-console-inert]');
        var returnFocus = null;

        if (/Mac|iPhone|iPad/.test(navigator.platform || '')) {
            root.querySelectorAll('[data-console-shortcut]').forEach(function (key) { key.textContent = '⌘K'; });
        }

        if (scrollKeyPrefix) {
            var scrollKey = scrollKeyPrefix + window.location.pathname;
            try {
                var savedScroll = sessionStorage.getItem(scrollKey);
                if (savedScroll !== null) {
                    navScroller.scrollTop = Number(savedScroll) || 0;
                }
            } catch (e) {}
            sidebar.addEventListener('click', function (event) {
                var link = event.target.closest('.tl-console-nav-link[href]');
                if (!link || link.target === '_blank' || link.hasAttribute('download') || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                var destination = new URL(link.href, window.location.href);
                if (destination.origin !== window.location.origin) return;
                try {
                    sessionStorage.setItem(scrollKeyPrefix + window.location.pathname, String(navScroller.scrollTop));
                    sessionStorage.setItem(scrollKeyPrefix + destination.pathname, String(navScroller.scrollTop));
                } catch (e) {}
            });
        }

        function closeMenus(except) {
            root.querySelectorAll('details[open]:not([data-console-tree])').forEach(function (item) {
                if (item !== except) item.open = false;
            });
        }

        function syncTheme() {
            setTheme(null, root);
        }

        function setInert(value) {
            inertTargets.forEach(function (el) { el.toggleAttribute('inert', value); });
        }

        function syncSidebarState() {
            var hidden = !desktop.matches && !root.classList.contains('is-open');
            sidebar.toggleAttribute('inert', hidden);
            sidebar.setAttribute('aria-hidden', hidden ? 'true' : 'false');
        }

        function closeDrawer(restore) {
            var wasOpen = root.classList.contains('is-open');
            if (wasOpen) closeMenus();
            root.classList.remove('is-open');
            body.classList.remove('tl-console-drawer-open');
            if (toggle) toggle.setAttribute('aria-expanded', 'false');
            setInert(false);
            syncSidebarState();
            if (restore !== false && wasOpen && returnFocus) {
                try { returnFocus.focus({ preventScroll: true }); } catch (e) { returnFocus.focus(); }
            }
            returnFocus = null;
        }

        function openDrawer() {
            if (desktop.matches) return;
            closeMenus();
            returnFocus = toggle || document.activeElement;
            root.classList.add('is-open');
            body.classList.add('tl-console-drawer-open');
            if (toggle) toggle.setAttribute('aria-expanded', 'true');
            setInert(true);
            syncSidebarState();
            var first = focusable(sidebar)[0];
            if (first) {
                try { first.focus({ preventScroll: true }); } catch (e) { first.focus(); }
            }
        }

        function setCollapsed(collapsed) {
            collapsed = !!collapsed && desktop.matches;
            document.documentElement.dataset.consoleCollapsed = collapsed ? 'true' : 'false';
            body.classList.toggle('tl-console-collapsed', collapsed);
            root.classList.toggle('is-collapsed', collapsed);
            if (collapse) {
                collapse.setAttribute('aria-label', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
                collapse.title = collapsed ? 'Expand sidebar' : 'Collapse sidebar';
            }
            root.dispatchEvent(new CustomEvent('tl-console-resize', {
                bubbles: true, detail: { width: parseFloat(getComputedStyle(root).getPropertyValue(
                    collapsed ? '--tl-console-collapsed-width' : '--tl-console-width')) || (collapsed ? 64 : 280) }
            }));
        }

        /* ── Jump to a report: the studio switcher's searchable list, filled with this studio's reports and
           analyses. Up to 500 arrive at once and filter instantly in the browser; a larger set shows a short
           preview and typing searches every report on the server (searchScopes). ── */
        function jumpLinks() {
            return Array.prototype.filter.call(jumpMenu.querySelectorAll('a'), function (link) { return !link.hidden; });
        }

        function highlightJump(link) {
            jumpMenu.querySelectorAll('a.is-highlighted').forEach(function (item) {
                item.classList.remove('is-highlighted'); item.removeAttribute('aria-selected');
            });
            if (link) {
                link.classList.add('is-highlighted'); link.setAttribute('aria-selected', 'true');
                jumpInput.setAttribute('aria-activedescendant', link.id);
                if (link.scrollIntoView) link.scrollIntoView({ block: 'nearest' });
            } else jumpInput.removeAttribute('aria-activedescendant');
        }

        function settleJump() {
            var empty = jumpMenu.querySelector('[data-jump-empty]');
            if (empty) empty.textContent = jumpMenu._jumpNone ? 'No reports or analyses to open yet.' : 'No reports match.';
            highlightJump(jumpLinks()[0] || null);
        }

        function renderJump(data) {
            jumpMenu.querySelectorAll('a').forEach(function (link) { link.remove(); });
            var anchor = jumpMenu.querySelector('[data-scope-hint]');
            data.results.forEach(function (item) {
                jumpMenu.insertBefore(scopeLink(jumpMenu, item, item.href), anchor);
            });
            var more = !!(data.pagination && data.pagination.has_next);
            if (more) jumpMenu.dataset.scopeSource = jumpMenu.dataset.jumpSource; else delete jumpMenu.dataset.scopeSource;
            anchor.textContent = jumpMenu._scopeHint = jumpMenu._hintDefault;
            jumpMenu._jumpNone = !more && !data.results.length;
            jumpMenu.querySelector('[data-jump-loading]').hidden = true;
            anchor.hidden = !more || !!jumpInput.value.trim();
            filterScopeMenu(jumpMenu, jumpInput);
            settleJump();
            /* Enter pressed before the list arrived opens the first match as soon as it does. */
            if (jumpMenu._jumpEnter) {
                jumpMenu._jumpEnter = false;
                var first = jump.open && jumpLinks()[0];
                if (first) first.click();
            }
        }

        function loadJump(force) {
            if (jumpMenu._jumpBusy) return;
            if (!force && jumpMenu._jumpAt && Date.now() - jumpMenu._jumpAt < 60000) return;
            var controller = new AbortController();
            jumpMenu._jumpBusy = controller;
            var timeout = window.setTimeout(function () { controller.abort(); }, 10000);
            var hint = jumpMenu.querySelector('[data-scope-hint]');
            function attempt(count) {
                return fetch(jumpMenu.dataset.jumpSource, {
                    credentials: 'same-origin', cache: 'no-store', signal: controller.signal, headers: { Accept: 'application/json' }
                }).then(function (response) {
                    if (!response.ok) throw new Error('jump list failed');
                    return response.json();
                }).then(function (data) {
                    if (!Array.isArray(data.results)) throw new Error('jump list malformed');
                    jumpMenu._jumpAt = Date.now(); jumpMenu._jumpFailed = false;
                    renderJump(data);
                }).catch(function (error) {
                    if (controller.signal.aborted) throw error;
                    if (count < 1) return new Promise(function (resolve) { window.setTimeout(resolve, 1200); }).then(function () { return attempt(count + 1); });
                    throw error;
                });
            }
            attempt(0).catch(function () {
                jumpMenu._jumpFailed = true;
                jumpMenu.querySelector('[data-jump-loading]').hidden = true;
                var empty = jumpMenu.querySelector('.tl-console-scope-empty');
                if (empty) empty.hidden = true;
                if (hint) { hint.textContent = 'Could not load reports. Keep typing to try again.'; hint.hidden = false; }
            }).then(function () {
                window.clearTimeout(timeout);
                jumpMenu._jumpBusy = null;
            });
        }

        /* Closing forgets the query: the next visit starts from the whole list. */
        function resetJump() {
            jumpMenu._jumpEnter = false;
            if (jumpInput.value) { jumpInput.value = ''; filterScopeMenu(jumpMenu, jumpInput); settleJump(); }
        }

        function openJump() {
            // Nothing to open while the bar is not shown (presenting a report, say).
            if (!jump || !jump.getClientRects().length) return false;
            closeMenus(jump);
            closeDrawer(false);
            if (!jump.open) resetJump();
            jump.open = true;
            try { jumpInput.focus({ preventScroll: true }); } catch (e) { jumpInput.focus(); }
            jumpInput.select();
            loadJump(false);
            return true;
        }

        function closeJump(restoreFocus) {
            jump.open = false;
            resetJump();
            if (restoreFocus) { var summary = jump.querySelector('summary'); if (summary) summary.focus({ preventScroll: true }); }
        }

        window.TrellumConsoleShell.openJump = openJump;
        if (jump) {
            jumpMenu._hintDefault = jumpMenu.querySelector('[data-scope-hint]').textContent;
            jump.addEventListener('toggle', function () {
                if (!jump.open) { resetJump(); return; }
                loadJump(false);
                try { jumpInput.focus({ preventScroll: true }); } catch (e) { jumpInput.focus(); }
            });
            jumpMenu.addEventListener('tl-scope-updated', settleJump);
            jumpInput.addEventListener('input', function () {
                /* The generic scope-menu handler filters; this keeps the highlight on the first match and quietly
                   retries a failed load. */
                if (jumpMenu._jumpFailed) loadJump(true);
                if (jumpMenu._jumpSettle) window.cancelAnimationFrame(jumpMenu._jumpSettle);
                jumpMenu._jumpSettle = window.requestAnimationFrame(function () { jumpMenu._jumpSettle = 0; settleJump(); });
            });
            jumpInput.addEventListener('keydown', function (event) {
                /* A key pressed before the pending re-highlight ran acts on the filtered list, and the late
                   re-highlight must not move the selection back afterwards. */
                if (jumpMenu._jumpSettle) {
                    window.cancelAnimationFrame(jumpMenu._jumpSettle);
                    jumpMenu._jumpSettle = 0;
                    settleJump();
                }
                var links = jumpLinks();
                if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                    event.preventDefault();
                    if (!links.length) return;
                    var at = links.indexOf(jumpMenu.querySelector('a.is-highlighted'));
                    var step = event.key === 'ArrowDown' ? 1 : -1;
                    highlightJump(links[(at + step + links.length) % links.length]);
                } else if (event.key === 'Enter') {
                    event.preventDefault();
                    var chosen = jumpMenu.querySelector('a.is-highlighted:not([hidden])') || links[0];
                    if (chosen) chosen.click();
                    else if (!jumpMenu.querySelector('[data-jump-loading]').hidden) jumpMenu._jumpEnter = true;
                } else if (event.key === 'Escape') {
                    event.preventDefault();
                    closeJump(true);
                }
            });
            jumpMenu.addEventListener('mousemove', function (event) {
                /* Browsers send a mousemove at the resting pointer after the list scrolls; only a pointer that
                   actually moved takes the highlight from the arrow keys. */
                if (event.clientX === jumpMenu._jumpPointerX && event.clientY === jumpMenu._jumpPointerY) return;
                jumpMenu._jumpPointerX = event.clientX; jumpMenu._jumpPointerY = event.clientY;
                var link = event.target.closest && event.target.closest('a');
                if (link && !link.classList.contains('is-highlighted')) highlightJump(link);
            });
            jumpMenu.addEventListener('click', function (event) {
                if (event.target.closest('a')) closeJump(false);
            });
            jump.addEventListener('focusout', function (event) {
                if (event.relatedTarget && !jump.contains(event.relatedTarget)) jump.open = false;
            });
        }

        // A widget that never arrives must not leave a dead-looking button behind.
        var pendingAssistant = root.querySelector('.tl-console-assistant-pending');
        if (pendingAssistant) window.setTimeout(function () { pendingAssistant.hidden = true; }, 6000);

        syncTheme();
        setCollapsed(stored('tl-console-collapsed') === '1');
        syncSidebarState();
        var title = root.querySelector('[data-console-page-title]');
        setPageTitle(title ? title.textContent : '', root);
        if (title) new ResizeObserver(function () { checkTitleFit(title); }).observe(title);

        if (toggle) toggle.addEventListener('click', function () {
            if (root.classList.contains('is-open')) closeDrawer(); else openDrawer();
        });
        if (backdrop) backdrop.addEventListener('click', function () { closeDrawer(); });
        if (close) close.addEventListener('click', function () { closeDrawer(); });
        if (collapse) collapse.addEventListener('click', function () {
            var collapsed = !root.classList.contains('is-collapsed');
            try { localStorage.setItem('tl-console-collapsed', collapsed ? '1' : '0'); } catch (e) {}
            setCollapsed(collapsed);
        });
        root.addEventListener('click', function (event) {
            var button = event.target.closest('[data-console-theme-choice]');
            if (!button) return;
            setTheme(button.dataset.consoleThemeChoice, root);
        });
        root.addEventListener('input', function (event) {
            var input = event.target.closest('[data-scope-menu] .tl-console-scope-filter');
            if (input) filterScopeMenu(input.parentElement, input);
        });
        root.addEventListener('toggle', function (event) {
            var details = event.target;
            if (!details.open || details.hasAttribute('data-console-tree')) return;
            closeMenus(details);
            if (details.matches('.tl-console-context .tl-console-switcher')) {
                var bottom = details.querySelector('summary').getBoundingClientRect().bottom;
                details.style.setProperty('--switcher-bottom', bottom + 'px');
            }
        }, true);
        document.addEventListener('click', function (event) {
            /* Choice pickers re-render (and detach) the clicked option before
               the event reaches the document, so use the dispatch-time path. */
            var path = event.composedPath ? event.composedPath() : [];
            var details = null;
            for (var i = 0; i < path.length && !details; i += 1) {
                if (path[i].tagName === 'DETAILS') details = path[i];
            }
            if (!details && event.target.closest) details = event.target.closest('details');
            if (!details || !root.contains(details)) closeMenus();
        });
        document.addEventListener('keydown', function (event) {
            if (event.defaultPrevented) return;
            if (event.key === 'Escape') {
                var menu = root.querySelector('details[open]:not([data-console-tree])');
                if (menu) {
                    event.preventDefault();
                    menu.open = false;
                    menu.querySelector('summary').focus({ preventScroll: true });
                } else if (root.classList.contains('is-open')) {
                    event.preventDefault();
                    closeDrawer();
                }
            }
            if (!root.classList.contains('is-open') || event.key !== 'Tab') return;
            var items = focusable(sidebar);
            if (!items.length) return;
            var first = items[0], last = items[items.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        });
        desktop.addEventListener('change', function () {
            closeDrawer(false);
            setCollapsed(stored('tl-console-collapsed') === '1');
            syncSidebarState();
        });
        dark.addEventListener('change', syncTheme);
        requestAnimationFrame(function () {
            root.dataset.consoleReady = 'true';
            document.documentElement.dataset.consoleReady = 'true';
        });
    }

    /* Ctrl/Cmd+K is bound here, once for the whole document: it focuses the page's own search field (marked
       data-page-search) when the page has one in view, and otherwise opens the jump list. A page with neither leaves
       the browser's shortcut alone. */
    function visiblePageSearch() {
        var fields = document.querySelectorAll('[data-page-search]');
        for (var i = 0; i < fields.length; i += 1) {
            var field = fields[i];
            if (!field.disabled && !field.closest('[inert]') && field.getClientRects().length
                    && getComputedStyle(field).visibility !== 'hidden') return field;
        }
        return null;
    }
    document.addEventListener('keydown', function (event) {
        if ((event.key || '').toLowerCase() === 'escape' && event.target && event.target.matches
                && event.target.matches('[data-page-search]') && !event.target.value) {
            event.target.blur();
            return;
        }
        if (!(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey || (event.key || '').toLowerCase() !== 'k') return;
        if (document.querySelector('.error-log-drawer.open, .validation-drawer.open, .server-log-drawer.open, dialog[open], #metModal:not([hidden])')) return;
        var field = visiblePageSearch();
        if (field) {
            event.preventDefault();
            document.querySelectorAll('[data-console-shell] details[open]:not([data-console-tree])').forEach(function (menu) { menu.open = false; });
            field.focus();
            if (field.select) field.select();
        } else if (window.TrellumConsoleShell.openJump && window.TrellumConsoleShell.openJump()) {
            event.preventDefault();
        }
    });

    var activeActionMenu;
    function releaseActionMenu(menu) {
        menu.removeAttribute('data-positioned');
        if (activeActionMenu && activeActionMenu.menu === menu) {
            activeActionMenu.controller.abort();
            activeActionMenu = null;
        }
    }

    // Table actions float outside the scrolling content from the first frame.
    // Measure against the viewport, including the space occupied by the fixed header.
    function placeActionMenu(trigger, menu, dismiss, alignStart) {
        if (activeActionMenu) releaseActionMenu(activeActionMenu.menu);
        var gutter = 12, gap = 4;
        var viewport = document.documentElement;
        var header = document.querySelector('.tl-console-header');
        var ceiling = header ? Math.max(0, header.getBoundingClientRect().bottom) : 0;
        var anchor = trigger.getBoundingClientRect();
        menu.style.maxHeight = '';
        var box = menu.getBoundingClientRect();
        var left = alignStart ? anchor.left : anchor.right - box.width;
        var below = viewport.clientHeight - anchor.bottom - gutter - gap;
        var above = anchor.top - ceiling - gutter - gap;
        var opensAbove = box.height > below && above > below;
        menu.style.maxHeight = Math.max(0, opensAbove ? above : below) + 'px';
        menu.style.left = Math.max(gutter, Math.min(left, viewport.clientWidth - box.width - gutter)) + 'px';
        menu.style.top = opensAbove ? 'auto' : (anchor.bottom + gap) + 'px';
        menu.style.bottom = opensAbove ? (viewport.clientHeight - anchor.top + gap) + 'px' : 'auto';
        menu.setAttribute('data-positioned', '');

        var controller = new AbortController();
        activeActionMenu = { menu: menu, controller: controller };
        // A scroll that brought the trigger into view may still be queued
        // when it is clicked. Only dismiss if the anchor actually moved.
        window.addEventListener('scroll', function (event) {
            if (!menu.isConnected) { releaseActionMenu(menu); return; }
            if (event.composedPath().includes(menu)) return;
            var current = trigger.getBoundingClientRect();
            if (current.top !== anchor.top || current.left !== anchor.left) dismiss();
        }, { capture: true, signal: controller.signal });
        window.addEventListener('resize', dismiss, { signal: controller.signal });
    }

    window.TrellumConsoleShell = {
        init: init, prepare: prepare, setPageTitle: setPageTitle, setTheme: setTheme,
        refreshHealth: pollHealth, placeActionMenu: placeActionMenu, releaseActionMenu: releaseActionMenu
    };
    document.querySelectorAll('[data-console-shell]').forEach(init);
}());

/* A select that reveals one of several sections (the SSO page's identity
   source). Keep the server-rendered visibility in sync with changes and
   any choice restored by the browser. */
(function () {
    var sel = document.querySelector('select[data-reveals]');
    if (!sel) return;
    function show() {
        document.querySelectorAll('[data-reveal]').forEach(function (el) {
            el.hidden = el.getAttribute('data-reveal') !== sel.value;
        });
    }
    sel.addEventListener('change', show);
    show();
}());

(function () {
    var nativeSnapshot = null, nativeTimeout = null, feedback = null, slowStartedAt = 0, slowLabel = '';
    var recordKey = 'trellum-navigation-feedback';
    function navigationScope(path) {
        var match = /^(\/s\/[^/]+\/[^/]+|\/orgs\/[^/]+)\//.exec(path);
        return match && match[1];
    }
    function forget() { try { sessionStorage.removeItem(recordKey); } catch (e) {} }
    function remember(record) { try { sessionStorage.setItem(recordKey, JSON.stringify(record)); } catch (e) {} }
    function clear(quiet) {
        clearTimeout(nativeTimeout); nativeTimeout = null;
        if (feedback) { feedback.dispose(); feedback = null; }
        forget();
        var restored = nativeSnapshot;
        if (nativeSnapshot) {
            nativeSnapshot.main.inert = nativeSnapshot.inert;
            window.TrellumConsoleShell.setPageTitle(nativeSnapshot.title);
            nativeSnapshot.links.forEach(function (entry) { entry.node.classList.toggle('active', entry.active); if (entry.current) entry.node.setAttribute('aria-current', entry.current); else entry.node.removeAttribute('aria-current'); });
            nativeSnapshot = null;
        }
        document.querySelectorAll('[data-console-native-pending]').forEach(function (node) { node.remove(); });

        var status = document.querySelector('[data-console-navigation-native-status]'); if (status) status.textContent = '';
        if (restored) {
            window.scrollTo(restored.position[0], restored.position[1]);
            var focus = restored.focus;
            if (!focus || !focus.isConnected || !focus.getClientRects().length) focus = document.querySelector('[data-console-toggle]');
            if (focus) focus.focus({preventScroll:true});
            if (quiet !== true) document.dispatchEvent(new CustomEvent('console:native-restored', {detail: {url: location.href}}));
        }
    }
    // The only way a pending page is abandoned: Cancel loading or Escape. A slow page keeps loading.
    function cancel() {
        if (!nativeSnapshot) return;
        window.stop(); clear();
        if (window.TrellumSettingsForms) window.TrellumSettingsForms.resume();
    }
    function slowNotice() {
        if (!nativeSnapshot || !feedback) return;
        feedback.message('Still loading ' + slowLabel + '…');
        var status = document.querySelector('[data-console-navigation-native-status]');
        if (status) status.textContent = 'Still loading ' + slowLabel + '…';
    }
    document.addEventListener('visibilitychange', function () {
        clearTimeout(nativeTimeout);
        if (nativeSnapshot && !document.hidden) nativeTimeout = setTimeout(slowNotice, Math.max(0, 15000 - (Date.now() - slowStartedAt)));
    });
    window.TrellumConsoleShell.cancelNavigation = cancel;
    /* Only elements inside a data-console-nav region (or carrying it) show loading feedback: templates mark the
       links and GET forms that open a console page. data-console-no-feedback opts one out. Report hosts, downloads
       and APIs are never marked, so they keep the browser's own navigation. */
    function pageURL(url) {
        return url.origin === location.origin && /^https?:$/.test(url.protocol) &&
            !(url.pathname === location.pathname && url.search === location.search && url.hash);
    }
    function begin(url, label, link) {
        var main = document.querySelector('main,[data-console-catalog]');
        var pageTitle = document.querySelector('[data-console-page-title]');
        if (!main || !pageTitle) return false;
        clear(true);
        nativeSnapshot = { main: main, inert: main.inert, position: [scrollX,scrollY], focus: document.activeElement, title: pageTitle.textContent, links: Array.from(document.querySelectorAll('.tl-console-nav-link')).map(function (node) { return {node: node, active: node.classList.contains('active'), current: node.getAttribute('aria-current')}; }) };
        history.replaceState(Object.assign({}, history.state || {}, {
            trellumNativePosition: {url:location.href, position:nativeSnapshot.position}
        }), '', location.href);
        var drawerClose = document.querySelector('[data-console-close]');
        if (drawerClose && drawerClose.closest('[data-console-shell]').classList.contains('is-open')) drawerClose.click();
        window.TrellumConsoleShell.setPageTitle(label);
        if (link && link.matches('.tl-console-nav-link')) document.querySelectorAll('.tl-console-nav-link').forEach(function (node) {
            // The application area remains selected while switching pages within it.
            if (node.closest('.tl-console-areas') && !link.closest('.tl-console-areas')) return;
            var active = node === link; node.classList.toggle('active', active);
            if (active) node.setAttribute('aria-current', 'page'); else node.removeAttribute('aria-current');
        });
        var record = { destination: url.href, startedAt: Date.now(), shownAt: 0, label: label };
        var sameScope = navigationScope(url.pathname) && navigationScope(url.pathname) === navigationScope(location.pathname);
        if (sameScope) remember(record);
        // Retain the page's geometry while preventing edits to a departing form.
        main.inert = true;
        feedback = window.TrellumNavigationFeedback.start({ root: main, label: label, native: true, cancel: cancel,
            onShow: function (at) {
                // WebKit may defer scroll events while the document response is pending.
                // Restore the outgoing viewport before painting loading feedback too.
                window.scrollTo(nativeSnapshot.position[0], nativeSnapshot.position[1]);
                record.shownAt = at; if (sameScope) remember(record);
            }
        });
        slowStartedAt = Date.now(); slowLabel = label;
        if (!document.hidden) nativeTimeout = setTimeout(slowNotice, 15000);
        document.dispatchEvent(new CustomEvent('console:native-start', {detail: {url: url.href}}));
        return true;
    }
    window.addEventListener('click', function (event) {
        var link = event.target.closest && event.target.closest('a[href]');
        if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey ||
            link.hasAttribute('download') || link.hasAttribute('data-console-no-feedback') || (link.target && link.target !== '_self')) return;
        if (!link.closest('[data-console-nav]')) return;
        var url = new URL(link.href);
        if (!pageURL(url)) return;
        // Runs after delegated dirty guards and enhanced/report-host owners.
        if (!event.trellumLeaveConfirmed && window.TrellumSettingsForms && !window.TrellumSettingsForms.confirmLeave(document)) {
            event.preventDefault(); return;
        }
        if (window.TrellumSettingsForms) window.TrellumSettingsForms.nativeLeave();
        var heading = document.querySelector('main h1,[data-console-page-title]');
        var title = link.querySelector('.tl-console-label');
        var label = title ? title.textContent : url.pathname === location.pathname && heading ? heading.textContent : link.textContent;
        begin(url, label.trim() || 'page', link);
    });
    window.addEventListener('submit', function (event) {
        var form = event.target, submitter = event.submitter;
        if (event.defaultPrevented || !form.matches('form') || form.hasAttribute('data-console-no-feedback')) return;
        var method = (submitter && submitter.getAttribute('formmethod')) || form.method;
        var target = (submitter && submitter.getAttribute('formtarget')) || form.target;
        if (method.toLowerCase() !== 'get' || (target && target !== '_self')) return;
        if (!form.closest('[data-console-nav]')) return;
        var url = new URL((submitter && submitter.getAttribute('formaction')) || form.action, location.href);
        if (!pageURL(url)) return;
        if (!event.trellumLeaveConfirmed && window.TrellumSettingsForms && !window.TrellumSettingsForms.confirmLeave(document, form)) {
            event.preventDefault(); return;
        }
        event.trellumLeaveConfirmed = true;
        url.search = new URLSearchParams(new FormData(form)).toString();
        if (submitter && submitter.name) url.searchParams.append(submitter.name, submitter.value);
        if (window.TrellumSettingsForms) window.TrellumSettingsForms.nativeLeave();
        var heading = document.querySelector('main h1,[data-console-page-title]');
        begin(url, heading ? heading.textContent.trim() : 'page');
    });
    window.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && nativeSnapshot) { event.preventDefault(); cancel(); }
    });
    // Keep the locked outgoing document at its captured position, including
    // browser scroll restoration before the incoming document has committed.
    window.addEventListener('scroll', function () {
        if (nativeSnapshot && (scrollX !== nativeSnapshot.position[0] || scrollY !== nativeSnapshot.position[1])) {
            window.scrollTo(nativeSnapshot.position[0], nativeSnapshot.position[1]);
        }
    }, { passive: true });
    window.addEventListener('pageshow', function (event) {
        if (event.persisted || nativeSnapshot) clear();
        var saved = history.state && history.state.trellumNativePosition;
        if (saved && saved.url === location.href && Array.isArray(saved.position)) {
            requestAnimationFrame(function () { window.scrollTo(saved.position[0], saved.position[1]); });
        }
    });
    window.addEventListener('pagehide', function () {
        clearTimeout(nativeTimeout);
        if (feedback) feedback.dispose();
    });
    // Only carry timing metadata across an exact native destination in the same scope.
    // Authentication, redirects and stale records never inherit console feedback.
    var landing = null;
    try { landing = JSON.parse(sessionStorage.getItem(recordKey)); } catch (e) {}
    forget();
    var arrival = performance.getEntriesByType('navigation')[0];
    if (landing && (!arrival || (arrival.type === 'navigate' && arrival.redirectCount === 0)) &&
            landing.destination === location.href && navigationScope(location.pathname) &&
            typeof landing.label === 'string' && landing.label.length <= 200 &&
            Number.isFinite(landing.startedAt) && Date.now() >= landing.startedAt && Date.now() - landing.startedAt < 30000 &&
            (!landing.shownAt || (Number.isFinite(landing.shownAt) && landing.shownAt >= landing.startedAt && landing.shownAt <= Date.now()))) {
        var landingRoot = document.querySelector('main,[data-console-catalog]');
        var arriving = window.TrellumNavigationFeedback.start({ root: landingRoot, label: landing.label,
            startedAt: landing.startedAt, shownAt: landing.shownAt });
        var primaryReady = function () { arriving.finish().then(arriving.dispose); };
        if (document.querySelector('[data-console-catalog]')) {
            window.addEventListener('trellum:catalog-ready', primaryReady, { once: true });
            window.addEventListener('trellum:catalog-failed', primaryReady, { once: true });
        } else if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', primaryReady, { once: true });
        else primaryReady();
        window.addEventListener('pagehide', arriving.dispose, { once: true });
    }

}());
