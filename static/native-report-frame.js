/* Package-owned validated HTML only; opaque script-only frame shared by hosts. */
(function () {
    'use strict';
    function presentation(documentHTML) {
        var config = document.getElementById('nativeFrameLayout');
        if (!config) return documentHTML;
        var asset = JSON.parse(config.textContent);
        if (typeof asset.source !== 'string' || asset.source.length > 8192 ||
            !/^'sha256-[A-Za-z0-9+/]{43}='$/.test(asset.hash)) return documentHTML;
        var doc = new DOMParser().parseFromString(documentHTML, 'text/html');
        // Keep the stored output and its approval binding unchanged. Only this
        // fixed host asset is added at display time; no report-provided script
        // or origin is granted. Parent and document CSP both require its hash.
        doc.querySelectorAll('meta[http-equiv="Content-Security-Policy"]').forEach(function (meta) {
            meta.content = meta.content.replace(/(^|;)\s*script-src\s+([^;]+)/g, function (value) { return value + ' ' + asset.hash; });
        });
        var script = doc.createElement('script'); script.textContent = asset.source; doc.body.appendChild(script);
        return '<!DOCTYPE html>' + doc.documentElement.outerHTML;
    }
    window.TrellumNativeFrame = function (container, payload, privateReport, interaction) {
        var frame = document.createElement('iframe');
        frame.title = payload.title + (privateReport ? ' · private native report' : ' · report');
        frame.setAttribute('sandbox', 'allow-scripts');
        frame.referrerPolicy = 'no-referrer';
        var port = null, layoutPort = null, pending = 0, scrollTimer = null, closed = false;
        var state = interaction && interaction.state || {}, lastState = state;
        var restored = !(typeof state.pageScroll === 'number' && Number.isFinite(state.pageScroll) && state.pageScroll >= 0 && state.pageScroll <= 1000000);
        var presented = !(interaction && interaction.onLayoutReady), presenting = false;
        if (!presented) frame.style.visibility = 'hidden';
        function restoreScroll() {
            if (!closed && presented && !restored && frame.getClientRects().length) {
                restored = true; window.scrollTo(0, state.pageScroll);
            }
        }
        function present() {
            if (presented) { restoreScroll(); return; }
            if (presenting) return;
            presenting = true;
            Promise.resolve(interaction.onLayoutReady()).then(function (allowed) {
                if (closed || !frame.isConnected || allowed === false) return;
                presented = true; frame.style.visibility = ''; restoreScroll();
            });
        }
        function remember(value) {
            lastState = value;
            if (interaction && interaction.onState && presented && restored && frame.isConnected && frame.getClientRects().length && !document.hidden) {
                interaction.onState(Object.assign({}, value, { pageScroll: Math.min(1000000, Math.max(0, window.scrollY)) }));
            }
        }
        function scrolled() {
            clearTimeout(scrollTimer); scrollTimer = setTimeout(function () { remember(lastState); }, 200);
        }
        frame.addEventListener('load', function () {
            if (closed || !frame.isConnected) return;
            if (layoutPort) layoutPort.close();
            var sizing = new MessageChannel(); layoutPort = sizing.port1;
            layoutPort.onmessage = function (event) {
                var message = event.data;
                if (closed || !frame.isConnected || !message || message.type !== 'height' ||
                    !Number.isInteger(message.value) || message.value < 1 || message.value > 1000000) return;
                cancelAnimationFrame(pending);
                pending = requestAnimationFrame(function () {
                    if (closed || !frame.isConnected) return;
                    frame.style.height = message.value + 'px';
                    frame.setAttribute('scrolling', message.scrollable === true ? 'yes' : 'no');
                    container.dataset.nativeFit = 'true';
                    present();
                });
            };
            layoutPort.start();
            frame.contentWindow.postMessage({ type: 'trellum-native-layout', version: 1 }, '*', [sizing.port2]);
            if (interaction) {
                if (port) port.close();
                var channel = new MessageChannel(); port = channel.port1;
                port.onmessage = function (event) {
                    if (!frame.isConnected || !event.data || JSON.stringify(event.data).length > 65536) return;
                    var message = event.data;
                    if (message.type === 'ready' && message.value && message.value.version === 1) {
                        if (interaction.state) port.postMessage({ type: 'restore', value: interaction.state });
                        if (interaction.onReady) interaction.onReady();
                    } else if (message.type === 'selection' && interaction.onSelect) interaction.onSelect(message.value);
                    else if (message.type === 'queue_sync' && interaction.onQueueSync) interaction.onQueueSync(message.value);
                    else if (message.type === 'queue_send' && interaction.onQueueSend) interaction.onQueueSend(message.value);
                    else if (message.type === 'open_queue' && interaction.onOpenQueue) interaction.onOpenQueue(message.value === true);
                    else if (message.type === 'state' && message.value && typeof message.value === 'object') remember(message.value);
                    else if (message.type === 'selecting' && interaction.onSelecting) interaction.onSelecting(message.value === true);
                };
                port.start();
                // Opaque sandbox origins require '*'. The transferred port goes
                // only to this exact, validated native frame's contentWindow.
                frame.contentWindow.postMessage({ type: 'fw-native-connect', version: 1 }, '*', [channel.port2]);
            }
        });
        frame.trellumInteraction = {
            select: function (on) { if (port) port.postMessage({ type: 'select', value: !!on }); },
            syncQueue: function (items) { if (port) port.postMessage({ type: 'queue_sync', value: Array.isArray(items) ? items : [] }); },
            close: function () {
                closed = true; cancelAnimationFrame(pending); clearTimeout(scrollTimer);
                if (port) port.close(); if (layoutPort) layoutPort.close(); port = layoutPort = null;
                window.removeEventListener('scroll', scrolled);
                if (container.firstElementChild === frame) delete container.dataset.nativeFit;
            }
        };
        if (interaction) window.addEventListener('scroll', scrolled, { passive: true });
        frame.srcdoc = presentation(payload.html);
        delete container.dataset.nativeFit;
        container.replaceChildren(frame);
        return frame;
    };
})();
