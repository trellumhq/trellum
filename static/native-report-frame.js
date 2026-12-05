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
        if (doc.documentElement.getAttribute('data-theme') === 'trellum dark') {
            doc.documentElement.style.colorScheme = 'dark';
            doc.documentElement.style.background = '#111315';
        }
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
        frame.allow = 'fullscreen';
        frame.setAttribute('allowfullscreen', '');
        frame.referrerPolicy = 'no-referrer';
        if (!document.getElementById('tlNativePresentationStyle')) {
            var ps = document.createElement('style');
            ps.id = 'tlNativePresentationStyle';
            ps.textContent = 'body.tl-native-presenting [data-console-shell],body.tl-native-presenting #privateReviewBar,'
                + 'body.tl-native-presenting [data-assistant-mount],body.tl-native-presenting .assistant-report-toolbar,'
                + 'body.tl-native-presenting #privateReportLicence{display:none!important}'
                + '[data-native-report].is-native-presenting iframe,body.tl-native-presenting #privateReportFrame iframe{'
                + 'position:fixed!important;inset:0!important;width:100vw!important;height:100dvh!important;max-height:100dvh!important;z-index:10002!important}';
            document.head.appendChild(ps);
        }
        var previousFrames = (interaction && interaction.preservePrevious) ? Array.from(container.querySelectorAll('iframe')) : [];
        var port = null, layoutPort = null, pending = 0, resizePending = 0, scrollTimer = null, closed = false;
        var state = interaction && interaction.state || {}, lastState = state;
        var restored = !(typeof state.pageScroll === 'number' && Number.isFinite(state.pageScroll) && state.pageScroll > 0 && state.pageScroll <= 1000000);
        var presented = false, presenting = false, lastViewportHeight = 0, restoreDeadline = 0;
        function commitSwap() {
            if (previousFrames.length) {
                previousFrames.forEach(function (oldFrame) {
                    if (oldFrame === frame) return;
                    if (oldFrame.trellumInteraction) oldFrame.trellumInteraction.close();
                    oldFrame.removeAttribute('srcdoc');
                    oldFrame.remove();
                });
                previousFrames = [];
                frame.style.position = '';
                frame.style.top = '';
                frame.style.left = '';
                frame.style.width = '';
                frame.style.pointerEvents = '';
            }
            container.dataset.nativeFit = 'true';
        }
        function viewportPayload() {
            var vh = Math.max(480, Math.min(4000, Math.round(window.innerHeight || 900)));
            return { type: 'viewport', height: vh, sticky: privateReport ? 156 : 112 };
        }
        function onParentResize() {
            if (closed || !layoutPort || !frame.isConnected) return;
            cancelAnimationFrame(resizePending);
            resizePending = requestAnimationFrame(function () {
                if (closed || !layoutPort || !frame.isConnected) return;
                var vp = viewportPayload();
                if (vp.height !== lastViewportHeight) {
                    lastViewportHeight = vp.height;
                    layoutPort.postMessage(vp);
                }
            });
        }
        frame.style.opacity = '0';
        if (interaction && interaction.onLayoutReady) frame.style.visibility = 'hidden';
        function restoreScroll() {
            if (!closed && presented && !restored && frame.getClientRects().length) {
                if (!restoreDeadline) restoreDeadline = Date.now() + 1500;
                window.scrollTo(0, state.pageScroll);
                var maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
                if (maxScroll >= state.pageScroll - 2 || Date.now() >= restoreDeadline) {
                    restored = true;
                }
            }
        }
        function reveal() {
            if (closed || !frame.isConnected) return;
            if (interaction && interaction.onLayoutReady) {
                // Keep Chat hidden until dark srcdoc layout/paint settles, then clear
                // visibility before finishOpening() reveals #privateReportPane.
                if (!previousFrames.length) frame.style.visibility = '';
                Promise.resolve(interaction.onLayoutReady()).then(function (allowed) {
                    if (closed || !frame.isConnected || allowed === false) {
                        if (previousFrames.length && frame.isConnected) {
                            if (frame.trellumInteraction) frame.trellumInteraction.close();
                            frame.removeAttribute('srcdoc');
                            frame.remove();
                        }
                        return;
                    }
                    presented = true;
                    frame.style.visibility = '';
                    frame.style.opacity = '';
                    commitSwap();
                    restoreScroll();
                });
                return;
            }
            presented = true;
            frame.style.visibility = '';
            frame.style.opacity = '';
            commitSwap();
            restoreScroll();
        }
        function present() {
            if (presented) { restoreScroll(); return; }
            if (presenting) return;
            presenting = true;
            requestAnimationFrame(function () {
                requestAnimationFrame(reveal);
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
                if (closed || !frame.isConnected || !message) return;
                if (message.type === 'presenting') {
                    var on = !!message.value;
                    document.body.classList.toggle('tl-native-presenting', on);
                    container.classList.toggle('is-native-presenting', on);
                    if (!on && layoutPort) onParentResize();
                    return;
                }
                if (message.type === 'toggles' && interaction && interaction.onState &&
                    Array.isArray(message.value) && message.value.length <= 128 &&
                    message.value.every(function (value) { return Number.isInteger(value) && value >= -1; })) {
                    remember(Object.assign({}, lastState, { toggles: message.value }));
                    return;
                }
                if (message.type !== 'height' ||
                    !Number.isInteger(message.value) || message.value < 1 || message.value > 1000000) return;
                cancelAnimationFrame(pending);
                pending = requestAnimationFrame(function () {
                    if (closed || !frame.isConnected) return;
                    frame.style.height = message.value + 'px';
                    frame.setAttribute('scrolling', message.scrollable === true ? 'yes' : 'no');
                    if (!previousFrames.length) container.dataset.nativeFit = 'true';
                    present();
                });
            };
            layoutPort.start();
            var initialVp = viewportPayload();
            lastViewportHeight = initialVp.height;
            frame.contentWindow.postMessage({
                type: 'trellum-native-layout',
                version: 1,
                viewportHeight: initialVp.height,
                stickyOffset: initialVp.sticky,
                trackToggles: !!(interaction && interaction.onState)
            }, '*', [sizing.port2]);
            if (interaction) {
                if (port) port.close();
                var channel = new MessageChannel(); port = channel.port1;
                port.onmessage = function (event) {
                    var maxLen = (event.data && event.data.type === 'chart_captured') ? 1800000 : 65536;
                    if (!frame.isConnected || !event.data || JSON.stringify(event.data).length > maxLen) return;
                    var message = event.data;
                    if (message.type === 'ready' && message.value && message.value.version === 1) {
                        if (interaction.state) port.postMessage({ type: 'restore', value: interaction.state });
                        if (Array.isArray(state.toggles)) layoutPort.postMessage({ type: 'restore-toggles', value: state.toggles });
                        if (interaction.onReady) interaction.onReady();
                    } else if (message.type === 'selection' && interaction.onSelect) interaction.onSelect(message.value);
                    else if (message.type === 'chart_captured' && interaction.onChartCaptured) interaction.onChartCaptured(message.value);
                    else if (message.type === 'queue_sync' && interaction.onQueueSync) interaction.onQueueSync(message.value);
                    else if (message.type === 'queue_send' && interaction.onQueueSend) interaction.onQueueSend(message.value);
                    else if (message.type === 'open_queue' && interaction.onOpenQueue) interaction.onOpenQueue(message.value === true);
                    else if (message.type === 'state' && message.value && typeof message.value === 'object') {
                        remember(Object.assign({}, message.value, { toggles: lastState.toggles }));
                    }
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
            captureChart: function (targetId, nonce) {
                if (port) port.postMessage({ type: 'capture_chart', targetId: targetId, nonce: nonce });
            },
            syncQueue: function (items) { if (port) port.postMessage({ type: 'queue_sync', value: Array.isArray(items) ? items : [] }); },
            close: function () {
                if (presented && restored && !document.hidden) remember(lastState);
                closed = true; cancelAnimationFrame(pending); cancelAnimationFrame(resizePending); clearTimeout(scrollTimer);
                document.body.classList.remove('tl-native-presenting');
                container.classList.remove('is-native-presenting');
                document.removeEventListener('keydown', onNativeEsc);
                if (port) port.close(); if (layoutPort) layoutPort.close(); port = layoutPort = null;
                window.removeEventListener('resize', onParentResize);
                window.removeEventListener('scroll', scrolled);
                if (container.firstElementChild === frame) delete container.dataset.nativeFit;
            }
        };
        function onNativeEsc(ev) {
            if (ev.key === 'Escape' && !closed && layoutPort && document.body.classList.contains('tl-native-presenting')) {
                ev.preventDefault();
                layoutPort.postMessage({ type: 'exit-presentation' });
            }
        }
        document.addEventListener('keydown', onNativeEsc);
        window.addEventListener('resize', onParentResize, { passive: true });
        if (interaction) window.addEventListener('scroll', scrolled, { passive: true });
        frame.srcdoc = presentation(payload.html);
        delete container.dataset.nativeFit;
        if (previousFrames.length) {
            frame.style.position = 'absolute';
            frame.style.top = '0';
            frame.style.left = '0';
            frame.style.width = '100%';
            frame.style.pointerEvents = 'none';
            container.appendChild(frame);
        } else {
            container.replaceChildren(frame);
        }
        return frame;
    };
})();
