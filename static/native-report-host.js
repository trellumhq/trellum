(function () {
    'use strict';
    var root = document.querySelector('[data-native-report]');
    if (!root || !root.querySelector('[data-native-frame]')) return;
    var container = root.querySelector('[data-native-frame]'), status = root.querySelector('[data-native-status]');
    var controller, timer, deadline, serial = 0, mounted = false, disposed = false;
    function clear() {
        container.querySelectorAll('iframe').forEach(function (frame) {
            if (frame.trellumInteraction) frame.trellumInteraction.close();
            frame.removeAttribute('srcdoc');
        });
        container.replaceChildren(); mounted = false;
        root.querySelector('[data-native-licence]').hidden = true;
        root.querySelector('[data-native-source]').removeAttribute('href');
        root.querySelector('[data-native-licence-text]').textContent = '';
    }
    function stop() { ++serial; clearTimeout(timer); clearTimeout(deadline); if (controller) controller.abort(); controller = null; }
    function dispose() {
        if (disposed) return;
        disposed = true; stop(); clear(); observer.disconnect();
        document.removeEventListener('visibilitychange', visibility);
        document.removeEventListener('console:native-start', departing);
        document.removeEventListener('console:native-restored', restored);
        window.removeEventListener('pagehide', pagehide);
        window.removeEventListener('pageshow', pageshow);
    }
    function load() {
        if (!root.isConnected) { dispose(); return; }
        if (document.hidden || disposed) return;
        stop(); var current = serial, checking = mounted, timedOut = false, request = new AbortController(); controller = request;
        var requestDeadline = deadline = setTimeout(function () { timedOut = true; request.abort(); }, 15000);
        fetch(root.dataset.contentUrl, {method: checking ? 'HEAD' : 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: request.signal, headers: {'Accept': 'application/json'}}).then(function (response) {
            if (!response.ok || response.redirected) { var error = new Error(); error.status = response.status; throw error; }
            return checking ? null : response.json();
        }).then(function (payload) {
            if (current !== serial || disposed || document.hidden || request.signal.aborted) return;
            if (!root.isConnected) { dispose(); return; }
            if (!mounted) {
                window.TrellumNativeFrame(container, payload); mounted = true;
                root.querySelector('[data-native-source]').href = payload.source_url;
                root.querySelector('[data-native-licence-text]').textContent = payload.licence_text;
                root.querySelector('[data-native-licence]').hidden = false;
            }
            status.textContent = ''; timer = setTimeout(load, 15000);
        }).catch(function (error) {
            if (current !== serial || disposed || document.hidden || error.name === 'AbortError' && !timedOut) return;
            clear(); status.textContent = error.status === 403 || error.status === 404 ? 'Report access is unavailable.' : 'This report version is unavailable. Checking availability…';
            timer = setTimeout(load, 15000);
        }).finally(function () {
            clearTimeout(requestDeadline);
            if (controller === request) controller = null;
        });
    }
    function visibility() { stop(); clear(); if (!document.hidden) load(); }
    function departing() { stop(); clear(); }
    function restored() { if (root.isConnected) load(); else dispose(); }
    function pagehide(event) { if (event.persisted) departing(); else dispose(); }
    function pageshow(event) { if (event.persisted) restored(); }
    var observer = new MutationObserver(function () { if (!root.isConnected) dispose(); });
    observer.observe(document.body, {childList: true, subtree: true});
    document.addEventListener('visibilitychange', visibility);
    document.addEventListener('console:native-start', departing);
    document.addEventListener('console:native-restored', restored);
    window.addEventListener('pagehide', pagehide);
    window.addEventListener('pageshow', pageshow);
    load();
})();
