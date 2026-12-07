/* Fixed presentation bridge. No network, storage or host actions. */
(function () {
    'use strict';
    if (window.parent === window) return;
    var port = null, observer = null, pending = 0, fallback = 0, lastHeight = 0;
    function applyViewport(vh, sticky) {
        var rootStyle = document.documentElement.style;
        if (typeof vh === 'number' && isFinite(vh)) {
            rootStyle.setProperty('--fw-viewport-height', Math.max(320, Math.min(4000, Math.round(vh))) + 'px');
        }
        if (typeof sticky === 'number' && isFinite(sticky)) {
            rootStyle.setProperty('--fw-host-sticky-offset', Math.max(0, Math.min(600, Math.round(sticky))) + 'px');
        }
    }
    function measure() {
        pending = 0;
        if (fallback) { clearTimeout(fallback); fallback = 0; }
        if (!port || document.hidden) return;
        if (document.body && document.body.classList.contains('fw-presenting')) return;
        var height = Math.ceil(document.body.getBoundingClientRect().height);
        if (height > 0 && height !== lastHeight) {
            lastHeight = height;
            document.documentElement.style.overflowY = height > 1000000 ? 'auto' : 'hidden';
            port.postMessage({ type: 'height', value: Math.min(1000000, height), scrollable: height > 1000000 });
        } else if (!lastHeight) {
            fallback = setTimeout(measure, 50);
        }
    }
    var toggleGroup = '.fw-container .fw-toggle-group[data-filter-id]';
    function toggleGroups() {
        return Array.from(document.querySelectorAll(toggleGroup)).slice(0, 128);
    }
    function toggleButtons(group) {
        return Array.from(group.querySelectorAll('button.fw-toggle-btn'));
    }
    function rememberToggles(event) {
        var button = event.target.closest('button.fw-toggle-btn');
        if (!button || !button.closest(toggleGroup)) return;
        port.postMessage({ type: 'toggles', value: toggleGroups().map(function (group) {
            return toggleButtons(group).findIndex(function (option) { return option.getAttribute('aria-pressed') === 'true'; });
        }) });
    }
    function restoreToggles(values) {
        if (!Array.isArray(values) || values.length > 128) return;
        toggleGroups().forEach(function (group, index) {
            var choice = values[index];
            if (!Number.isInteger(choice) || choice < 0) return;
            var button = toggleButtons(group)[choice];
            // Use the report's filter handler so the widget and its data agree.
            if (button && button.getAttribute('aria-pressed') !== 'true') button.click();
        });
    }
    function schedule() { if (!pending) pending = requestAnimationFrame(measure); }
    window.addEventListener('message', function (event) {
        if (port || event.source !== window.parent || !event.data ||
            event.data.type !== 'trellum-native-layout' || event.data.version !== 1 || event.ports.length !== 1) return;
        port = event.ports[0];
        applyViewport(event.data.viewportHeight, event.data.stickyOffset);
        var trackToggles = event.data.trackToggles === true;
        if (trackToggles) document.addEventListener('click', rememberToggles);
        port.onmessage = function (msg) {
            var d = msg && msg.data;
            if (!d) return;
            if (d.type === 'viewport') {
                applyViewport(d.height, d.sticky);
                schedule();
            } else if (d.type === 'restore-toggles' && trackToggles) {
                document.removeEventListener('click', rememberToggles);
                try { restoreToggles(d.value); }
                finally { document.addEventListener('click', rememberToggles); }
            } else if (d.type === 'exit-presentation') {
                document.dispatchEvent(new CustomEvent('trellum:exit-presentation'));
            }
        };
        port.start();
        // Intrinsic height must be independent of the iframe viewport, including
        // after filtering a long table down to a shorter result.
        document.body.style.minHeight = '0';
        document.body.style.display = 'flow-root';
        observer = new ResizeObserver(schedule); observer.observe(document.body);
        var lastPresenting = !!(document.body && document.body.classList.contains('fw-presenting'));
        var presObserver = new MutationObserver(function () {
            var now = !!(document.body && document.body.classList.contains('fw-presenting'));
            if (now === lastPresenting) return;
            lastPresenting = now;
            if (port) port.postMessage({ type: 'presenting', value: now });
            if (!now) { lastHeight = 0; schedule(); }
        });
        if (document.body) presObserver.observe(document.body, { attributes: true, attributeFilter: ['class'] });
        window.addEventListener('pagehide', function () { presObserver.disconnect(); }, { once: true });
        // Measure synchronously before scheduling rAF: hidden out-of-process
        // sandboxed iframes (Chrome IsolateSandboxedIframes) throttle rAF and
        // ResizeObserver until the parent reveals the frame.
        measure();
        schedule();
    });
    window.addEventListener('resize', schedule);
    document.addEventListener('visibilitychange', schedule);
    window.addEventListener('pagehide', function () {
        cancelAnimationFrame(pending); clearTimeout(fallback); if (observer) observer.disconnect(); if (port) port.close();
    });
})();
