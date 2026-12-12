/* Report page "Options" menu: consolidates the framework's own Export
 * control (.fw-export-wrap, rendered unconditionally by every build --
 * trellum/components/header.py::ReportHeader) and this workstream's three
 * injected header buttons (Email delivery, Share, Activity) into ONE
 * dropdown, rather than up to four separate buttons crowding the header.
 *
 * Host/registry split: this file is the HOST -- it owns the button, the
 * dropdown (a native picker on mobile), and a tiny registry
 * (window.__reportMenu.register). It does not
 * know what an "Email delivery" item does; static/report_delivery.js,
 * static/report_share.js and static/report_views.js each register their
 * own item instead of mounting their own header button (see each file's
 * own autoMount()). This file also detects and forwards the framework's
 * native export actions itself (detectExport() below) -- nothing else
 * knows those exist.
 *
 * Load order matters: this script must run BEFORE the three widget scripts
 * (see apps.runner.executor.portal_extensions()["scripts"]) so
 * window.__reportMenu.register already exists by the time any of them try
 * to call it. All four are `defer` scripts (trellum/rendering/
 * html_builder.py), which execute in document order, so listing this one
 * first is sufficient -- no readiness race to guard against here.
 *
 * If nothing ever registers (e.g. an anonymous share view with export
 * disabled), the button never mounts at all -- see ensureButton(), only
 * ever called from register().
 *
 * Same frozen-URL delivery as the other three (apps.reports.views
 * .menu_widget_js) and the same FOUC-safety pattern established for them:
 * the stylesheet is injected synchronously, before this file does anything
 * that could create the button, and the button also carries the same look
 * inline as a second, redundant guarantee.
 */
(function () {
    'use strict';

    var OPTIONS_SVG = '<svg viewBox="0 0 20 20" fill="currentColor"><circle cx="4" cy="10" r="1.7"/><circle cx="10" cy="10" r="1.7"/><circle cx="16" cy="10" r="1.7"/></svg>';

    var CSS = ''
        + '.rmw-header-btn{position:relative;display:inline-flex;align-items:center;gap:4px;color:rgba(255,255,255,0.7);'
        + 'font-size:13px;font-weight:500;padding:5px 12px;border-radius:6px;background:rgba(0,0,0,0.2);'
        + 'border:1px solid rgba(255,255,255,0.15);cursor:pointer;transition:background .12s,color .12s;white-space:nowrap}'
        + '.rmw-header-btn:hover{background:rgba(0,0,0,0.35);color:#fff}'
        + '.rmw-header-btn[aria-expanded="true"]{background:rgba(255,255,255,0.28);color:#fff}'
        + '.rmw-header-icon{display:inline-flex}'
        + '.rmw-header-icon svg{width:14px;height:14px}'
        + '@media(max-width:640px){.rmw-header-btn span:not(.rmw-header-icon){display:none}.rmw-header-btn{padding:6px 8px}}'
        + '.rmw-mobile-options,.rmw-mobile-scope,.rmw-monitor-link{display:none;min-width:0;min-height:44px;box-sizing:border-box;'
        + 'padding:0 8px;border:1px solid rgba(255,255,255,.25);border-radius:6px;background:rgba(0,0,0,.2);'
        + 'color:#fff;font-family:inherit;font-size:16px;line-height:1.2}'
        + '.rmw-mobile-options option,.rmw-mobile-options optgroup,.rmw-mobile-scope option{background:var(--bg-card,#fff);color:var(--text-main,var(--text,#111))}'
        + '@media(max-width:767px){#fwOptionsBtn,#fwOptionsDropdown{display:none!important}'
        + '#fwOptionsWrap{flex:0 0 96px;max-width:100%}.fw-header-right .rmw-mobile-options{display:block;width:100%;min-height:44px}}'
        // Options may be inside a short report iframe. Keep its menu out of the
        // report's scroll area even before the first open.
        + '#fwOptionsWrap{position:relative;display:inline-flex}'
        + '.rmw-dropdown{position:fixed;inset:0 auto auto 0;box-sizing:border-box;width:max-content;'
        + 'min-width:200px;max-width:min(320px,100% - 24px);overflow:auto;overscroll-behavior:contain;'
        + 'background:var(--bg-card,var(--bg-main,#fff));border:1px solid var(--border,var(--border-color,#ddd));'
        + 'border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,0.16);z-index:9150;padding:6px;'
        + 'opacity:0;visibility:hidden;transition:opacity .12s ease-out,visibility 0s .12s}'
        + '.rmw-dropdown.open{opacity:1;visibility:visible;transition-delay:0s}'
        + '.rmw-item{box-sizing:border-box;display:flex;align-items:center;gap:9px;width:100%;text-align:left;padding:8px 10px;'
        + 'border-radius:6px;border:none;background:none;cursor:pointer;font-size:13px;font-family:inherit;'
        + 'color:var(--text,var(--text-main,#1a1a2e));white-space:normal;overflow-wrap:anywhere}'
        + '.rmw-item-icon{display:inline-flex;flex:none;color:var(--text2,var(--text-muted,#8a8a99))}'
        + '.rmw-item-icon svg{width:16px;height:16px;display:block}'
        + '.rmw-item:hover .rmw-item-icon,.rmw-item:focus-visible .rmw-item-icon{color:inherit}'
        + '.rmw-item:hover,.rmw-item:focus-visible{background:var(--bg-hover,rgba(0,0,0,0.06))}'
        + '.rmw-item:focus-visible{outline:2px solid var(--focus,var(--accent,#4e79a7));outline-offset:-2px}'
        // prefers-reduced-motion: the state still changes (open/closed),
        // just instantly -- only the transition itself is removed.
        + '@media(prefers-reduced-motion:reduce){.rmw-header-btn,.rmw-dropdown,.rmw-dropdown.open{transition:none}}'
        + '.rmw-drawer{position:fixed;inset:0 0 0 auto;box-sizing:border-box;margin:0;padding:0;border:0;height:100%;max-height:none;display:none;'
        + 'width:480px;max-width:92vw;background:var(--bg-card,var(--bg-main,#fff));'
        + 'border-left:1px solid var(--border,var(--border-color,#ddd));box-shadow:-4px 0 24px rgba(0,0,0,.16);'
        + 'color:var(--text,var(--text-main,#1a1a2e));font:inherit;font-size:13px;flex-direction:column;'
        + 'opacity:0;transform:translateX(100%);pointer-events:none;'
        + 'transition:transform .2s ease-out,opacity .2s ease-out,display .2s allow-discrete,overlay .2s allow-discrete}'
        + '.rmw-drawer[open]{display:flex;opacity:1;transform:translateX(0);pointer-events:auto}'
        + '.rmw-drawer *{box-sizing:border-box}'
        + '.rmw-drawer::backdrop{background:transparent;pointer-events:none;'
        + 'transition:background .2s ease-out,display .2s allow-discrete,overlay .2s allow-discrete}'
        + '.rmw-drawer[open]::backdrop{background:rgba(0,0,0,.3);pointer-events:auto}'
        + '@starting-style{.rmw-drawer[open]{opacity:0;transform:translateX(100%)}.rmw-drawer[open]::backdrop{background:transparent}}'
        + '@media(prefers-reduced-motion:reduce){.rmw-drawer,.rmw-drawer::backdrop{transition:none}}'
        + '.rmw-drawer{--rmw-padding:24px}'
        + '.rmw-drawer-header{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;flex-shrink:0;'
        + 'padding:var(--rmw-padding);border-bottom:1px solid var(--border,var(--border-color,#ddd))}'
        + '.rmw-drawer-header h2{font-size:24px;font-weight:600;line-height:1.4;margin:0}'
        + '.rmw-drawer-subtitle{font-size:12px;line-height:1.4;color:var(--text2,var(--text-secondary,#777));margin-top:4px;overflow-wrap:anywhere}'
        + '.rmw-drawer-close{background:none;border:none;font-size:24px;min-width:36px;min-height:36px;cursor:pointer;color:inherit}'
        + '.rmw-drawer-body{flex:1;min-height:0;overflow:auto;padding:var(--rmw-padding)}'
        + '@media(max-width:767px){.rmw-drawer{--rmw-padding:16px}.rmw-drawer button{min-height:44px}.rmw-drawer-close{min-width:44px}'
        + '.rmw-drawer :is(input:not([type=checkbox],[type=radio]),select,textarea){font-size:16px;min-height:44px}}'
        + '.rmw-cap-dialog{width:min(480px,calc(100vw - 32px));margin:auto;padding:0;border:1px solid var(--border,var(--border-color,#30363d));border-radius:12px;background:var(--bg-card,#181b1f);color:var(--text,var(--text-main,#f0f2f5));font:400 13.5px/1.45 "DM Sans","Inter",-apple-system,"Segoe UI",sans-serif;box-shadow:0 18px 48px rgba(0,0,0,0.36);overflow:hidden}'
        + '.rmw-cap-dialog::backdrop{background:rgba(0,0,0,0.52)}'
        + '.rmw-cap-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:13px 16px;border-bottom:1px solid var(--border,var(--border-color,#30363d))}'
        + '.rmw-cap-head h3{margin:0;font-size:15px;font-weight:600;line-height:1.3}'
        + '.rmw-cap-close{display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;padding:0;border:0;border-radius:6px;background:transparent;color:var(--text2,var(--text-muted,#8f96a3));cursor:pointer;font-size:18px;line-height:1}'
        + '.rmw-cap-close:hover{background:var(--bg-hover,rgba(127,127,127,0.14));color:var(--text,var(--text-main,#f0f2f5))}'
        + '.rmw-cap-body{padding:14px 16px;display:grid;gap:12px}'
        + '.rmw-cap-preview{display:flex;align-items:center;gap:10px;padding:8px;border:1px solid var(--border,var(--border-color,#30363d));border-radius:8px;background:var(--bg-main,var(--bg,rgba(127,127,127,0.06)))}'
        + '.rmw-cap-thumb{flex:none;width:72px;height:48px;object-fit:cover;border-radius:5px;border:1px solid var(--border,var(--border-color,#30363d));background:#111315}'
        + '.rmw-cap-meta{min-width:0;display:grid;gap:2px}'
        + '.rmw-cap-meta strong{font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
        + '.rmw-cap-meta span{font-size:12px;opacity:.75;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
        + '.rmw-cap-field{display:grid;gap:5px}'
        + '.rmw-cap-field label{font-size:12px;font-weight:600;opacity:.85}'
        + '.rmw-cap-field select{width:100%;height:34px;padding:0 10px;border-radius:7px;border:1px solid var(--border,var(--border-color,#30363d));background:var(--bg-main,var(--bg,#111315));color:inherit;font:inherit;font-size:13px}'
        + '.rmw-cap-field select option,.rmw-cap-field select optgroup{background:var(--bg-card,#181b1f);color:var(--text,var(--text-main,#f0f2f5))}'
        + '.rmw-cap-field select:focus-visible{outline:2px solid #0f766e;outline-offset:1px}'
        + '.rmw-cap-field textarea{width:100%;min-height:68px;max-height:140px;resize:vertical;padding:8px 10px;border-radius:7px;border:1px solid var(--border,var(--border-color,#30363d));background:var(--bg-main,var(--bg,#111315));color:inherit;font:inherit;font-size:13px;line-height:1.4;box-sizing:border-box}'
        + '.rmw-cap-field textarea::placeholder{opacity:.6}'
        + '.rmw-cap-field textarea:focus-visible{outline:2px solid #0f766e;outline-offset:1px}'
        + '.rmw-cap-hint{font-size:12px;opacity:.75;line-height:1.35;margin-top:2px}'
        + '.rmw-cap-status{margin:0;font-size:12.5px;color:var(--red,var(--accent-red,#dc2626))}'
        + '.rmw-cap-status[hidden]{display:none}'
        + '.rmw-cap-foot{display:flex;align-items:center;gap:8px;padding:12px 16px;border-top:1px solid var(--border,var(--border-color,#30363d));background:var(--bg-main,rgba(127,127,127,0.04))}'
        + '.rmw-cap-btn{display:inline-flex;align-items:center;justify-content:center;gap:5px;height:32px;padding:0 12px;border-radius:7px;font:500 12.5px/1 inherit;cursor:pointer;white-space:nowrap;border:1px solid transparent;transition:background .12s,border-color .12s,color .12s}'
        + '.rmw-cap-btn:disabled{opacity:.55;cursor:default}'
        + '.rmw-cap-btn-ghost{margin-right:auto;padding:0 8px;background:transparent;color:var(--text2,var(--text-muted,#8f96a3))}'
        + '.rmw-cap-btn-ghost:hover:not(:disabled){background:var(--bg-hover,rgba(127,127,127,0.12));color:inherit}'
        + '.rmw-cap-btn-secondary{border-color:var(--border,var(--border-color,#30363d));background:transparent;color:inherit}'
        + '.rmw-cap-btn-secondary:hover:not(:disabled){background:var(--bg-hover,rgba(127,127,127,0.12))}'
        + '.rmw-cap-btn-primary{border-color:#0f766e;background:#0f766e;color:#fff;font-weight:600}'
        + '.rmw-cap-btn-primary:hover:not(:disabled){background:#115e59;border-color:#115e59}'
        + '.rmw-cap-toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);z-index:9260;display:flex;flex-wrap:wrap;align-items:center;gap:8px;max-width:min(620px,calc(100vw - 24px));padding:9px 12px;border-radius:10px;border:1px solid var(--border,var(--border-color,#30363d));background:var(--bg-card,#181b1f);color:var(--text,var(--text-main,#f0f2f5));font:500 13px/1.35 "DM Sans","Inter",-apple-system,"Segoe UI",sans-serif;box-shadow:0 12px 32px rgba(0,0,0,0.34)}'
        + '.rmw-cap-toast-msg{margin-right:4px}'
        + '.rmw-cap-toast-btn{display:inline-flex;align-items:center;justify-content:center;height:28px;padding:0 10px;border-radius:6px;border:1px solid var(--border,var(--border-color,#30363d));background:transparent;color:inherit;font:500 12px/1 inherit;cursor:pointer;white-space:nowrap}'
        + '.rmw-cap-toast-btn:hover{background:var(--bg-hover,rgba(127,127,127,0.14))}'
        + '.rmw-cap-toast-link{display:inline-flex;align-items:center;justify-content:center;height:28px;padding:0 10px;border-radius:6px;border:1px solid #0f766e;background:#0f766e;color:#fff;font:600 12px/1 inherit;text-decoration:none;white-space:nowrap}'
        + '.rmw-cap-toast-link:hover{background:#115e59;border-color:#115e59;color:#fff;text-decoration:none}'
        + '.rmw-cap-toast-close{display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;padding:0;border:0;border-radius:6px;background:transparent;color:var(--text2,var(--text-muted,#8f96a3));cursor:pointer;font-size:16px;line-height:1}'
        + '.rmw-cap-toast-close:hover{background:var(--bg-hover,rgba(127,127,127,0.14));color:inherit}'
        + '.rmw-pick-bar{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);z-index:9250;display:flex;align-items:center;gap:10px;max-width:min(540px,calc(100vw - 24px));padding:8px 12px;border-radius:10px;border:1px solid var(--border,var(--border-color,#30363d));background:var(--bg-card,#181b1f);color:var(--text,var(--text-main,#f0f2f5));font:500 13px/1.35 "DM Sans","Inter",-apple-system,"Segoe UI",sans-serif;box-shadow:0 12px 32px rgba(0,0,0,0.34)}'
        + '.rmw-pick-cancel{flex:none;display:inline-flex;align-items:center;justify-content:center;height:28px;padding:0 10px;border-radius:6px;border:1px solid var(--border,var(--border-color,#30363d));background:transparent;color:inherit;font:inherit;font-size:12px;font-weight:500;cursor:pointer}'
        + '.rmw-pick-cancel:hover{background:var(--bg-hover,rgba(127,127,127,0.14))}'
        + '.rmw-pick-target{outline:2.5px solid #0f766e !important;outline-offset:3px;border-radius:8px;cursor:pointer !important;transition:outline-color .12s ease}'
        + '.rmw-pick-target:hover,.rmw-pick-target:focus-visible{outline-color:#2dd4bf !important}'
        + '@media(max-width:767px){.rmw-cap-foot{flex-wrap:wrap;justify-content:flex-end}.rmw-cap-btn{height:auto;min-height:44px}.rmw-cap-btn-ghost{margin-right:0;flex:1 1 100%;justify-content:flex-start}.rmw-cap-field select{height:auto;min-height:44px;font-size:16px}.rmw-cap-field textarea{font-size:16px}.rmw-cap-toast-btn,.rmw-cap-toast-link{height:auto;min-height:44px}.rmw-cap-close,.rmw-cap-toast-close{width:44px;height:44px}.rmw-pick-cancel{height:auto;min-height:44px}}';

    // Belt-and-suspenders against the button ever painting as a bare native
    // <button> -- see static/report_delivery.js's identical constant for
    // the FOUC bug this guards against and why the fix is "inject the
    // stylesheet before any element is created, AND duplicate the base
    // look inline".
    var HEADER_BTN_INLINE_STYLE = 'position:relative;display:inline-flex;align-items:center;gap:4px;'
        + 'color:rgba(255,255,255,0.7);font-size:13px;font-weight:500;padding:5px 12px;'
        + 'border-radius:6px;background:rgba(0,0,0,0.2);border:1px solid rgba(255,255,255,0.15);'
        + 'cursor:pointer;white-space:nowrap;box-sizing:border-box';

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    // ── style injection (synchronous, eager -- see the call at the bottom of
    // this file) ─────────────────────────────────────────────────────────
    var styleInjected = false;
    function injectStyle() {
        if (styleInjected) return;
        styleInjected = true;
        var style = document.createElement('style');
        style.id = 'rmwStyle';
        style.textContent = CSS;
        document.head.appendChild(style);
    }

    // ── registry ─────────────────────────────────────────────────────────
    // Items are plain {id, label, order, onSelect} objects. register() is
    // both "add a new item" and "update an existing one" -- a later call
    // with the same id merges onto the existing entry rather than
    // replacing it outright, so e.g. report_delivery.js can register once
    // with a full item (label + onSelect) and later refresh just the label
    // (subscription count changed) without resupplying onSelect.
    var ITEMS = [];

    function findIndex(id) {
        for (var i = 0; i < ITEMS.length; i++) {
            if (ITEMS[i].id === id) return i;
        }
        return -1;
    }

    function merge(existing, item) {
        var out = {};
        var k;
        if (existing) {
            for (k in existing) { if (existing.hasOwnProperty(k)) out[k] = existing[k]; }
        }
        for (k in item) { if (item.hasOwnProperty(k)) out[k] = item[k]; }
        return out;
    }

    // ── mount (lazy: only once something is actually registered) ───────────
    var mounted = false;
    var mobileOptions = window.matchMedia('(max-width: 767px)');
    var cancelActivePick = null;

    function ensureButton() {
        if (mounted) return;
        var right = document.querySelector('.fw-header-right');
        if (!right) {
            var header = document.querySelector('.fw-header');
            if (!header) return;  // not yet in the DOM -- a later register() can retry
            right = document.createElement('div');
            right.className = 'fw-header-right';
            header.appendChild(right);
        }
        mounted = true;
        injectStyle();

        var wrap = document.createElement('div');
        wrap.id = 'fwOptionsWrap';

        var btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'fwOptionsBtn';
        btn.className = 'rmw-header-btn';
        btn.style.cssText = HEADER_BTN_INLINE_STYLE;  // never paint as a bare native button -- see the constant's own comment
        btn.title = 'Report options';
        btn.setAttribute('aria-haspopup', 'menu');
        btn.setAttribute('aria-expanded', 'false');
        btn.setAttribute('aria-controls', 'fwOptionsDropdown');
        btn.innerHTML = '<span class="rmw-header-icon">' + OPTIONS_SVG + '</span><span>Options</span>';
        btn.addEventListener('click', function () {
            if (dropdown.classList.contains('open')) closeMenu(true);
            else openMenu(false);
        });

        var dropdown = document.createElement('div');
        dropdown.id = 'fwOptionsDropdown';
        dropdown.className = 'rmw-dropdown';
        dropdown.inert = true;
        dropdown.setAttribute('role', 'menu');
        dropdown.setAttribute('aria-label', 'Report options');

        wrap.appendChild(btn);
        wrap.appendChild(dropdown);
        var mobile = document.createElement('select');
        mobile.className = 'rmw-mobile-options';
        mobile.setAttribute('aria-label', 'Report options');
        mobile.innerHTML = '<option value="">Options</option>';
        mobile.addEventListener('change', function () {
            var id = mobile.value;
            mobile.value = '';
            if (id !== 'capture-analysis' && typeof cancelActivePick === 'function') cancelActivePick();
            if (id.indexOf('theme:') === 0) {
                var theme = document.getElementById('fwThemeSelect');
                if (theme) { theme.value = id.slice(6); theme.dispatchEvent(new Event('change', {bubbles:true})); }
                return;
            }
            var idx = findIndex(id);
            if (idx >= 0 && typeof ITEMS[idx].onSelect === 'function') ITEMS[idx].onSelect();
        });
        wrap.appendChild(mobile);
        right.insertBefore(wrap, right.firstChild);

        document.addEventListener('click', function (event) {
            if (wrap.contains(event.target)) return;
            closeMenu(document.activeElement === document.body || wrap.contains(document.activeElement));
        }, true);
        document.addEventListener('focusin', function (event) {
            if (!wrap.contains(event.target)) closeMenu(false);
        });
        wrap.addEventListener('keydown', function (event) {
            var open = dropdown.classList.contains('open');
            if (open && (event.key === 'Escape' || event.key === 'Tab')) {
                if (event.key === 'Escape') {
                    event.preventDefault();
                    event.stopPropagation();
                }
                closeMenu(true);
                return;
            }
            if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp'
                    && (!open || (event.key !== 'Home' && event.key !== 'End'))) return;
            if (event.target === mobile || event.defaultPrevented) return;
            event.preventDefault();
            if (!open) { openMenu(event.key === 'ArrowUp'); return; }
            var buttons = Array.from(dropdown.querySelectorAll('.rmw-item'));
            if (!buttons.length) return;
            var index = buttons.indexOf(document.activeElement);
            if (event.key === 'Home') index = 0;
            else if (event.key === 'End' || (index < 0 && event.key === 'ArrowUp')) index = buttons.length - 1;
            else index = (index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length;
            focusItem(buttons[index]);
        });
        window.addEventListener('resize', function () {
            if (dropdown.classList.contains('open')) positionMenu(dropdown);
        });
        document.addEventListener('scroll', function () {
            if (!dropdown.classList.contains('open')) return;
            var anchor = btn.getBoundingClientRect();
            if (anchor.bottom <= 0 || anchor.top >= document.documentElement.clientHeight) closeMenu(true);
            else positionMenu(dropdown);
        });
        mobileOptions.addEventListener('change', function () {
            closeMenu(wrap.contains(document.activeElement));
        });

        renderItems();
    }

    function renderItems() {
        var dropdown = document.getElementById('fwOptionsDropdown');
        if (!dropdown) return;
        var focusedItem = dropdown.contains(document.activeElement)
            ? document.activeElement.getAttribute('data-item-id') : null;
        var html = '';
        for (var i = 0; i < ITEMS.length; i++) {
            // ITEMS[i].icon is trusted SVG supplied by our own widget code
            // (never user input), so it is inlined, not escaped.
            html += '<button type="button" class="rmw-item" role="menuitem" tabindex="-1" data-item-id="'
                + esc(ITEMS[i].id) + '">'
                + '<span class="rmw-item-icon">' + (ITEMS[i].icon || '') + '</span>'
                + '<span class="rmw-item-label">' + esc(ITEMS[i].label) + '</span></button>';
        }
        dropdown.innerHTML = html;
        var mobile = document.querySelector('#fwOptionsWrap .rmw-mobile-options');
        if (mobile) {
            mobile.innerHTML = '<option value="">Options</option>';
            for (var m = 0; m < ITEMS.length; m++) {
                var option = document.createElement('option');
                option.value = ITEMS[m].id;
                option.textContent = ITEMS[m].label;
                mobile.appendChild(option);
            }
            var theme = document.getElementById('fwThemeSelect');
            if (theme && theme.options.length) {
                var group = document.createElement('optgroup');
                group.label = 'Report theme';
                for (var t = 0; t < theme.options.length; t++) {
                    var themeOption = document.createElement('option');
                    themeOption.value = 'theme:' + theme.options[t].value;
                    themeOption.textContent = theme.options[t].textContent;
                    themeOption.disabled = theme.disabled || theme.options[t].disabled;
                    group.appendChild(themeOption);
                }
                mobile.appendChild(group);
            }
        }
        var buttons = dropdown.querySelectorAll('.rmw-item');
        for (var j = 0; j < buttons.length; j++) {
            buttons[j].addEventListener('click', function (e) {
                var id = e.currentTarget.getAttribute('data-item-id');
                var idx = findIndex(id);
                closeMenu(true);
                if (id !== 'capture-analysis' && typeof cancelActivePick === 'function') cancelActivePick();
                if (idx >= 0 && typeof ITEMS[idx].onSelect === 'function') ITEMS[idx].onSelect();
            });
        }
        if (dropdown.classList.contains('open')) positionMenu(dropdown);
        if (focusedItem) {
            var replacement = Array.from(buttons).find(function (button) { return button.dataset.itemId === focusedItem; });
            focusItem(replacement || buttons[0]);
        }
    }

    // This bundle also runs without the portal shell, inside its own document.
    function positionMenu(menu) {
        var anchor = document.getElementById('fwOptionsBtn').getBoundingClientRect();
        var viewport = document.documentElement;
        var below = viewport.clientHeight - anchor.bottom - 16;
        var above = anchor.top - 16;
        var upwards = menu.scrollHeight + 2 > below && above > below;
        menu.style.maxHeight = Math.max(0, upwards ? above : below) + 'px';
        menu.style.left = Math.max(12, Math.min(viewport.clientWidth - 12, anchor.right) - menu.offsetWidth) + 'px';
        menu.style.top = upwards ? 'auto' : (anchor.bottom + 4) + 'px';
        menu.style.bottom = upwards ? (viewport.clientHeight - anchor.top + 4) + 'px' : 'auto';
    }

    function focusItem(item) {
        var menu = item.parentElement;
        item.focus({preventScroll: true});
        if (item.offsetTop < menu.scrollTop) menu.scrollTop = item.offsetTop;
        else if (item.offsetTop + item.offsetHeight > menu.scrollTop + menu.clientHeight) {
            menu.scrollTop = item.offsetTop + item.offsetHeight - menu.clientHeight;
        }
    }

    function openMenu(fromEnd) {
        var dropdown = document.getElementById('fwOptionsDropdown');
        var btn = document.getElementById('fwOptionsBtn');
        positionMenu(dropdown);
        dropdown.classList.add('open');
        dropdown.inert = false;
        btn.setAttribute('aria-expanded', 'true');
        var item = fromEnd ? dropdown.lastElementChild : dropdown.firstElementChild;
        if (item) focusItem(item);
    }

    function closeMenu(restoreFocus) {
        var dropdown = document.getElementById('fwOptionsDropdown');
        if (!dropdown.classList.contains('open')) return;
        dropdown.classList.remove('open');
        dropdown.inert = true;
        document.getElementById('fwOptionsBtn').setAttribute('aria-expanded', 'false');
        if (restoreFocus) {
            window.__reportMenu.getTrigger().focus({preventScroll: true});
        }
    }

    function mountDrawer(id, title, footer) {
        var dialog = document.createElement('dialog');
        dialog.id = id + 'Drawer';
        dialog.className = 'rmw-drawer';
        dialog.setAttribute('aria-labelledby', id + 'Title');
        dialog.innerHTML =
            '<div class="rmw-drawer-header">'
            + '<div><h2 id="' + id + 'Title"></h2><div class="rmw-drawer-subtitle" id="' + id + 'Subtitle"></div></div>'
            + '<button type="button" class="rmw-drawer-close" id="' + id + 'Close" autofocus title="Close" aria-label="Close">&times;</button>'
            + '</div><div class="rmw-drawer-body" id="' + id + 'Body"></div>' + (footer || '');
        dialog.querySelector('h2').textContent = title;
        var closeButton = dialog.querySelector('button[autofocus]');
        var opener;
        var pressedBackdrop;

        function onBackdrop(event) {
            return event.target === dialog && event.clientX < dialog.getBoundingClientRect().left;
        }

        function close() {
            if (!dialog.open) return;
            dialog.close();
            var target = opener && opener.isConnected && opener.getClientRects().length
                ? opener : window.__reportMenu.getTrigger();
            if (target) target.focus({preventScroll: true});
        }

        closeButton.addEventListener('click', close);
        dialog.addEventListener('pointerdown', function (event) { pressedBackdrop = onBackdrop(event); });
        dialog.addEventListener('click', function (event) {
            if (pressedBackdrop && onBackdrop(event)) close();
            pressedBackdrop = false;
        });
        dialog.addEventListener('cancel', function (event) {
            event.preventDefault();
            close();
        });
        dialog.addEventListener('keydown', function (event) {
            if (event.key === 'Escape') event.stopPropagation();
            if (event.key !== 'Tab' || event.defaultPrevented) return;
            var controls = Array.from(dialog.querySelectorAll('button,a[href],input,select,textarea,iframe,[tabindex]')).filter(function (control) {
                return control.tabIndex >= 0 && !control.matches(':disabled') && control.getClientRects().length
                    && getComputedStyle(control).visibility === 'visible';
            });
            var first = controls[0], last = controls[controls.length - 1];
            if (event.shiftKey ? document.activeElement === first : document.activeElement === last) {
                event.preventDefault();
                (event.shiftKey ? last : first).focus({preventScroll: true});
            }
        });
        document.body.appendChild(dialog);

        return {
            open: function (trigger) {
                opener = trigger || document.activeElement;
                if (!dialog.open) dialog.showModal();
                closeButton.focus({preventScroll: true});
            },
            close: close
        };
    }

    window.__reportMenu = {
        mountDrawer: mountDrawer,
        getTrigger: function () {
            var mobile = document.querySelector('#fwOptionsWrap .rmw-mobile-options');
            return mobile && mobileOptions.matches
                ? mobile : document.getElementById('fwOptionsBtn');
        },
        register: function (item) {
            if (!item || !item.id) return;
            var idx = findIndex(item.id);
            var merged = merge(idx >= 0 ? ITEMS[idx] : null, item);
            if (idx >= 0) ITEMS[idx] = merged; else ITEMS.push(merged);
            ITEMS.sort(function (a, b) { return (a.order || 0) - (b.order || 0); });
            ensureButton();
            renderItems();
        }
    };

    (function registerAccess() {
        var match = window.location.pathname.match(/^\/s\/([a-z0-9-]+)\/([a-z0-9-]+)\/r\/([A-Za-z0-9_-]+)\//);
        if (!match) match = window.location.pathname.match(/^\/content\/([a-z0-9-]+)\/([a-z0-9-]+)\/([A-Za-z0-9_-]+)\/builds\//);
        if (!match) return;
        var orgSlug = match[1], studioSlug = match[2], reportSlug = match[3];
        var accessUrl = '/s/' + orgSlug + '/' + studioSlug + '/r/' + reportSlug + '/access';
        function checkAccessMenu() {
            fetch(accessUrl, {credentials: 'same-origin', headers: {Accept: 'application/json'}})
                .then(function (response) { return response.ok && !response.redirected ? response.json() : null; })
                .then(function (data) {
                    if (!data || !data.can_manage) return;
                    window.__reportMenu.register({
                        id: 'access', order: 45, label: 'Access',
                        icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 2.5l6 2.5v4.5c0 3.5-2.5 6.5-6 8-3.5-1.5-6-4.5-6-8V5z"/><path d="M7 10l2 2 4-4"/></svg>',
                        onSelect: function () {
                            var destination = window;
                            try {
                                if (window.parent !== window && window.parent.TrellumConsoleReportHost) destination = window.parent;
                            } catch (error) {}
                            destination.location.assign(accessUrl);
                        }
                    });
                }).catch(function () {});
        }
        var access = window.__trellumReportAccess;
        if (access && typeof access === 'object' && 'admin' in access) {
            if (access.admin === true) checkAccessMenu();
        } else {
            var hostedParentShell = null;
            try {
                if (window.parent !== window && window.parent.TrellumConsoleReportHost) {
                    hostedParentShell = window.parent.document.querySelector('[data-console-shell]');
                }
            } catch (error) {}
            if (hostedParentShell) {
                if (hostedParentShell.querySelector('[data-console-nav-group="studio-settings"]')) checkAccessMenu();
            } else if (!/[?&]display=console(?:&|$)/.test(window.location.search)) {
                var localShell = document.querySelector('[data-console-shell]');
                if (!localShell || localShell.querySelector('[data-console-nav-group="studio-settings"]')) checkAccessMenu();
            } else {
                window._tlCheckAccessMenu = checkAccessMenu;
            }
        }

        function readCsrf() {
            var m = ('; ' + document.cookie).split('; csrftoken=');
            return m.length === 2 ? decodeURIComponent(m.pop().split(';').shift()) : '';
        }
        function makeUuid() {
            if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
            return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
                var r = Math.random() * 16 | 0;
                return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
            });
        }
        var apiPrefix = '/s/' + orgSlug + '/' + studioSlug + '/api/assistant';
        if (!access || access.developer) {
            var reportChatUrl = apiPrefix + '/reports/' + encodeURIComponent(reportSlug) + '/chat';
            fetch(reportChatUrl, {
                credentials: 'same-origin', cache: 'no-store', redirect: 'error',
                signal: AbortSignal.timeout(10000), headers: {Accept: 'application/json'}
            }).then(function (response) {
                return response.ok ? response.json() : null;
            }).then(function (entry) {
                if (!entry || !entry.actor) return;
                var busy = false, key = makeUuid();
                var status = document.createElement('p');
                status.hidden = true;
                status.setAttribute('role', 'status');
                window.__reportMenu.register({
                    id: 'report-chat', order: 26, label: 'Open in Chat',
                    onSelect: function () {
                        if (busy) return;
                        busy = true;
                        document.getElementById('fwOptionsWrap').after(status);
                        status.hidden = false;
                        status.textContent = 'Opening Chat…';
                        fetch(reportChatUrl, {
                            method: 'POST', credentials: 'same-origin', redirect: 'error',
                            signal: AbortSignal.timeout(15000),
                            headers: {
                                Accept: 'application/json', 'X-CSRFToken': readCsrf(),
                                'X-Trellum-Chat-Actor': entry.actor, 'Idempotency-Key': key
                            }
                        }).then(function (response) {
                            if (response.status === 403 || response.status === 404) {
                                throw new Error('You no longer have access to open this report in Chat.');
                            }
                            return response.json().then(function (data) {
                                if (!response.ok) throw new Error(data.error || 'Chat is unavailable.');
                                var destination = window;
                                try {
                                    if (window.parent !== window && window.parent.TrellumConsoleReportHost) destination = window.parent;
                                } catch (error) {}
                                destination.location.assign(data.chat_url);
                            });
                        }).catch(function (error) {
                            status.textContent = error.name === 'TimeoutError'
                                ? 'Chat opening could not be confirmed. Choose Open in Chat again to resume.'
                                : error.message;
                            busy = false;
                        });
                    }
                });
            }).catch(function () {});
        }

        fetch(apiPrefix + '/available?purpose=workspace', {
            credentials: 'same-origin',
            cache: 'no-store',
            headers: {Accept: 'application/json'}
        }).then(function (r) {
            return r.ok && !r.redirected ? r.json() : null;
        }).then(function (avail) {
            var contentKind = document.body.getAttribute('data-content-kind')
                || document.documentElement.getAttribute('data-content-kind');
            if (!avail || !avail.can_author_workspace || contentKind === 'analysis') return;
            var storageKey = 'trellum:capture-target:' + orgSlug + '/' + studioSlug;
            function workspaceHeaders(withJson) {
                var h = {
                    Accept: 'application/json',
                    'X-CSRFToken': readCsrf(),
                    'X-Trellum-Chat-Purpose': 'workspace'
                };
                if (withJson) h['Content-Type'] = 'application/json';
                if (avail.actor_id) h['X-Trellum-Chat-Actor'] = String(avail.actor_id);
                return h;
            }
            var activeToast = null;
            var activeCaptureCleanup = null;
            var fallbackPicker = null;
            function chatUrlFor(sessId) {
                return '/s/' + orgSlug + '/' + studioSlug + '/chat?conversation=' + encodeURIComponent(sessId) + '&intent=analysis';
            }
            function navigateToChat(sessId) {
                var url = chatUrlFor(sessId);
                var dest = window;
                try {
                    if (window.parent !== window && window.parent.TrellumConsoleReportHost) dest = window.parent;
                } catch (e) {}
                dest.location.assign(url);
            }
            function dismissCaptureToast() {
                if (!activeToast) return;
                document.removeEventListener('keydown', onToastKey, true);
                activeToast.remove();
                activeToast = null;
            }
            function onToastKey(ev) {
                if (ev.key === 'Escape') dismissCaptureToast();
            }
            function triggerCapturePicker() {
                dismissCaptureToast();
                if (window.fw && typeof window.fw.captureForAnalysis === 'function') {
                    window.fw.captureForAnalysis();
                } else if (typeof fallbackPicker === 'function') {
                    fallbackPicker();
                }
            }
            function showCaptureToast(sessId, compTitle, destLabel) {
                dismissCaptureToast();
                var toast = document.createElement('div');
                toast.className = 'rmw-cap-toast';
                toast.setAttribute('role', 'status');
                var msg = document.createElement('span');
                msg.className = 'rmw-cap-toast-msg';
                msg.textContent = (compTitle || 'Chart') + ' added to ' + (destLabel || 'analysis chat');
                var again = document.createElement('button');
                again.type = 'button';
                again.className = 'rmw-cap-toast-btn';
                again.textContent = 'Capture another';
                again.addEventListener('click', function () {
                    triggerCapturePicker();
                });
                var openLink = document.createElement('a');
                openLink.className = 'rmw-cap-toast-link';
                openLink.href = chatUrlFor(sessId);
                openLink.textContent = 'Open chat';
                openLink.addEventListener('click', function (ev) {
                    if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
                    ev.preventDefault();
                    navigateToChat(sessId);
                });
                var closeToast = document.createElement('button');
                closeToast.type = 'button';
                closeToast.className = 'rmw-cap-toast-close';
                closeToast.setAttribute('aria-label', 'Dismiss notification');
                closeToast.textContent = '×';
                closeToast.addEventListener('click', dismissCaptureToast);
                toast.append(msg, again, openLink, closeToast);
                document.body.appendChild(toast);
                activeToast = toast;
                document.addEventListener('keydown', onToastKey, true);
            }

            window._fwAnalysisHostDeliver = function (payload, filename, fallbackDownload) {
                dismissCaptureToast();
                if (typeof activeCaptureCleanup === 'function') activeCaptureCleanup(false);
                return new Promise(function (resolve) {
                    var prevFocus = document.activeElement;
                    var dialog = document.createElement('dialog');
                    dialog.className = 'fw-analysis-capture-ui rmw-cap-dialog';
                    dialog.setAttribute('aria-labelledby', 'fw-host-capture-title');
                    var src = (payload && payload.source) || {};
                    var head = document.createElement('div');
                    head.className = 'rmw-cap-head';
                    var h = document.createElement('h3');
                    h.id = 'fw-host-capture-title';
                    h.textContent = 'Send chart to analysis';
                    var closeBtn = document.createElement('button');
                    closeBtn.type = 'button';
                    closeBtn.className = 'rmw-cap-close';
                    closeBtn.setAttribute('aria-label', 'Close');
                    closeBtn.textContent = '×';
                    head.append(h, closeBtn);

                    var body = document.createElement('div');
                    body.className = 'rmw-cap-body';

                    var preview = document.createElement('div');
                    preview.className = 'rmw-cap-preview';
                    var b64 = payload && payload.image && payload.image.data_base64;
                    if (b64) {
                        var thumb = document.createElement('img');
                        thumb.className = 'rmw-cap-thumb';
                        thumb.src = 'data:image/png;base64,' + b64;
                        thumb.alt = src.component_title || 'Chart capture';
                        preview.appendChild(thumb);
                    }
                    var meta = document.createElement('div');
                    meta.className = 'rmw-cap-meta';
                    var compTitle = document.createElement('strong');
                    compTitle.textContent = src.component_title || src.component_id || 'Chart capture';
                    var filterKeys = (src.filters && typeof src.filters === 'object' && !Array.isArray(src.filters))
                        ? Object.keys(src.filters).filter(function (k) {
                            var v = src.filters[k];
                            return v != null && (typeof v !== 'object' || Object.keys(v).length > 0);
                        }) : [];
                    var sub = document.createElement('span');
                    sub.textContent = (src.report_name || reportSlug)
                        + (filterKeys.length ? ' · ' + filterKeys.length + (filterKeys.length === 1 ? ' active filter' : ' active filters') : '');
                    meta.append(compTitle, sub);
                    preview.appendChild(meta);

                    var field = document.createElement('div');
                    field.className = 'rmw-cap-field';
                    var destLabel = document.createElement('label');
                    destLabel.setAttribute('for', 'rmwCapDest');
                    destLabel.textContent = 'Destination chat';
                    var destSelect = document.createElement('select');
                    destSelect.id = 'rmwCapDest';
                    var newOpt = document.createElement('option');
                    newOpt.value = '__new__';
                    newOpt.textContent = 'New analysis chat';
                    newOpt.dataset.chatName = 'new analysis chat';
                    destSelect.appendChild(newOpt);
                    var destHint = document.createElement('span');
                    destHint.className = 'rmw-cap-hint';
                    destHint.id = 'rmwCapHint';
                    field.append(destLabel, destSelect, destHint);

                    var noteField = document.createElement('div');
                    noteField.className = 'rmw-cap-field';
                    var noteLabel = document.createElement('label');
                    noteLabel.setAttribute('for', 'rmwCapNote');
                    noteLabel.innerHTML = 'Context for chat <span style="font-weight:400;opacity:.7">(optional)</span>';
                    var noteInput = document.createElement('textarea');
                    noteInput.id = 'rmwCapNote';
                    noteInput.rows = 3;
                    noteInput.maxLength = 1000;
                    noteInput.placeholder = 'What should the analysis highlight about this chart?';
                    noteField.append(noteLabel, noteInput);

                    var statusEl = document.createElement('p');
                    statusEl.className = 'rmw-cap-status';
                    statusEl.setAttribute('role', 'status');
                    statusEl.hidden = true;

                    body.append(preview, field, noteField, statusEl);

                    var foot = document.createElement('div');
                    foot.className = 'rmw-cap-foot';
                    var dlBtn = document.createElement('button');
                    dlBtn.type = 'button';
                    dlBtn.className = 'rmw-cap-btn rmw-cap-btn-ghost';
                    dlBtn.textContent = 'Download .json';
                    var cancelBtn = document.createElement('button');
                    cancelBtn.type = 'button';
                    cancelBtn.className = 'rmw-cap-btn rmw-cap-btn-secondary';
                    cancelBtn.textContent = 'Cancel';
                    var addBtn = document.createElement('button');
                    addBtn.type = 'button';
                    addBtn.id = 'rmwCapAdd';
                    addBtn.className = 'rmw-cap-btn rmw-cap-btn-secondary';
                    addBtn.textContent = 'Add to chat';
                    var sendBtn = document.createElement('button');
                    sendBtn.type = 'button';
                    sendBtn.id = 'rmwCapSend';
                    sendBtn.className = 'rmw-cap-btn rmw-cap-btn-primary';
                    sendBtn.textContent = 'Add & open chat';
                    foot.append(dlBtn, cancelBtn, addBtn, sendBtn);

                    var settled = false, sessAbort = new AbortController(), submitAbort = null;
                    function cleanup(result) {
                        if (settled) return;
                        settled = true;
                        sessAbort.abort();
                        if (submitAbort) { submitAbort.abort(); submitAbort = null; }
                        if (activeCaptureCleanup === cleanup) activeCaptureCleanup = null;
                        try { if (dialog.open) dialog.close(); } catch (e) {}
                        dialog.remove();
                        if (prevFocus && prevFocus.isConnected && typeof prevFocus.focus === 'function') {
                            try { prevFocus.focus({preventScroll: true}); } catch (e) { prevFocus.focus(); }
                        }
                        resolve(result);
                    }
                    activeCaptureCleanup = cleanup;
                    dialog.addEventListener('cancel', function (ev) { ev.preventDefault(); cleanup(false); });
                    closeBtn.addEventListener('click', function () { cleanup(false); });
                    cancelBtn.addEventListener('click', function () { cleanup(false); });
                    dlBtn.addEventListener('click', function () {
                        cleanup(true);
                        if (typeof fallbackDownload === 'function') fallbackDownload();
                    });

                    function sessionDisplayName(s) {
                        var raw = (s && typeof s.title === 'string') ? s.title.trim() : '';
                        if (!raw || raw === 'New conversation') return 'Untitled analysis chat #' + s.id;
                        return raw;
                    }
                    function formatSessionLabel(s, isSaved) {
                        var label = sessionDisplayName(s);
                        if (typeof s.updated_at === 'number' && isFinite(s.updated_at)) {
                            try {
                                label += ' · ' + new Date(s.updated_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
                            } catch (e) {}
                        }
                        if (isSaved) label += ' (last used)';
                        return label;
                    }
                    var savedId = '';
                    try { savedId = sessionStorage.getItem(storageKey) || ''; } catch (e) {}
                    var userChangedDest = false;
                    var loadingSaved = !!savedId;
                    var submitting = false;
                    function syncActionButtons() {
                        var disableSubmit = submitting || loadingSaved;
                        sendBtn.disabled = disableSubmit;
                        addBtn.disabled = disableSubmit;
                        dlBtn.disabled = submitting;
                        destSelect.disabled = submitting;
                        noteInput.disabled = submitting;
                    }
                    function updateDestHint() {
                        if (loadingSaved) {
                            destHint.textContent = 'Loading your recent chats…';
                            return;
                        }
                        if (destSelect.value === '__new__') {
                            destHint.textContent = 'Creates a new private chat in AI workspace with this chart attached.';
                            return;
                        }
                        var opt = destSelect.options[destSelect.selectedIndex];
                        var name = (opt && opt.dataset.chatName) || (opt && opt.textContent) || 'selected chat';
                        destHint.textContent = 'Attaches this chart to "' + name + '" without sending a message yet.';
                    }
                    updateDestHint();
                    syncActionButtons();
                    destSelect.addEventListener('change', function () {
                        userChangedDest = true;
                        updateDestHint();
                    });

                    var sessTimer = setTimeout(function () { sessAbort.abort(); }, 15000);
                    fetch(apiPrefix + '/sessions?purpose=workspace', {
                        credentials: 'same-origin',
                        cache: 'no-store',
                        signal: sessAbort.signal,
                        headers: workspaceHeaders(false)
                    }).then(function (r) {
                        return r.ok && !r.redirected ? r.json().catch(function () { return null; }) : null;
                    }).then(function (data) {
                        clearTimeout(sessTimer);
                        loadingSaved = false;
                        if (settled || !dialog.isConnected) return;
                        var list = data && Array.isArray(data.sessions) ? data.sessions : [];
                        if (list.length) {
                            var group = document.createElement('optgroup');
                            group.label = 'Existing chats';
                            var foundSaved = false;
                            list.forEach(function (s) {
                                if (!s || s.id == null) return;
                                var opt = document.createElement('option');
                                opt.value = String(s.id);
                                var isSaved = !!savedId && opt.value === savedId;
                                opt.dataset.chatName = sessionDisplayName(s);
                                opt.textContent = formatSessionLabel(s, isSaved);
                                if (isSaved) foundSaved = true;
                                group.appendChild(opt);
                            });
                            if (group.children.length) {
                                destSelect.appendChild(group);
                                if (foundSaved && !userChangedDest) destSelect.value = savedId;
                            }
                            if (savedId && !foundSaved) {
                                try { sessionStorage.removeItem(storageKey); } catch (e) {}
                            }
                        } else if (savedId && data) {
                            try { sessionStorage.removeItem(storageKey); } catch (e) {}
                        }
                        syncActionButtons();
                        updateDestHint();
                    }).catch(function () {
                        clearTimeout(sessTimer);
                        loadingSaved = false;
                        if (settled || !dialog.isConnected) return;
                        syncActionButtons();
                        updateDestHint();
                    });

                    function setBusy(busy, activeMode) {
                        submitting = busy;
                        syncActionButtons();
                        addBtn.textContent = (busy && activeMode === 'stay') ? 'Adding…' : 'Add to chat';
                        sendBtn.textContent = (busy && activeMode === 'open') ? 'Opening…' : 'Add & open chat';
                    }
                    function submitCapture(openAfter) {
                        if (settled || submitting) return;
                        if (!b64 || b64.length > 1400000 || Math.ceil(b64.length * 3 / 4) > 1048576) {
                            statusEl.textContent = 'Chart image exceeds the 1 MiB capture upload limit.';
                            statusEl.hidden = false;
                            return;
                        }
                        setBusy(true, openAfter ? 'open' : 'stay');
                        statusEl.hidden = true;
                        statusEl.textContent = '';
                        if (submitAbort) submitAbort.abort();
                        var ctrl = submitAbort = new AbortController();
                        var submitTimer = setTimeout(function () { ctrl.abort(); }, 20000);
                        var chosen = destSelect.value || '__new__';
                        var selOpt = destSelect.options[destSelect.selectedIndex];
                        var destName = chosen === '__new__'
                            ? 'new analysis chat'
                            : '"' + ((selOpt && selOpt.dataset.chatName) || (selOpt && selOpt.textContent) || 'analysis chat') + '"';
                        var cleanNote = (noteInput.value || '').trim().slice(0, 1000);
                        var sessPromise = chosen !== '__new__'
                            ? Promise.resolve({id: chosen})
                            : fetch(apiPrefix + '/sessions', {
                                method: 'POST',
                                credentials: 'same-origin',
                                signal: ctrl.signal,
                                headers: workspaceHeaders(true),
                                body: JSON.stringify({purpose: 'workspace', scope: 'full'})
                            }).then(function (r) {
                                return r.json().catch(function () { return {}; }).then(function (j) {
                                    if (!r.ok) throw new Error((j && j.error) || 'Could not start AI workspace session.');
                                    return j;
                                });
                            });
                        sessPromise.then(function (sess) {
                            if (settled || ctrl.signal.aborted || !dialog.isConnected) return null;
                            var capBody = {
                                operation_uuid: makeUuid(),
                                origin: 'live_report',
                                note: cleanNote,
                                payload: {
                                    report_slug: reportSlug,
                                    source_url: src.url || '',
                                    component_id: src.component_id || '',
                                    component_title: src.component_title || '',
                                    png_base64: b64 || '',
                                    filters: (src.filters && typeof src.filters === 'object' && !Array.isArray(src.filters)) ? src.filters : {},
                                    captured_at: src.captured_at || new Date().toISOString()
                                }
                            };
                            return fetch(apiPrefix + '/sessions/' + encodeURIComponent(sess.id) + '/captures', {
                                method: 'POST',
                                credentials: 'same-origin',
                                signal: ctrl.signal,
                                headers: workspaceHeaders(true),
                                body: JSON.stringify(capBody)
                            }).then(function (cr) {
                                return cr.json().catch(function () { return {}; }).then(function (cj) {
                                    if (!cr.ok) throw new Error((cj && cj.error) || 'Capture upload failed.');
                                    return {sess: sess, capture: cj};
                                });
                            });
                        }).then(function (res) {
                            clearTimeout(submitTimer);
                            if (submitAbort === ctrl) submitAbort = null;
                            if (!res || settled || ctrl.signal.aborted || !dialog.isConnected) return;
                            try { sessionStorage.setItem(storageKey, String(res.sess.id)); } catch (e) {}
                            cleanup(true);
                            if (openAfter) {
                                navigateToChat(res.sess.id);
                            } else {
                                showCaptureToast(res.sess.id, src.component_title || src.component_id || 'Chart', destName);
                            }
                        }).catch(function (err) {
                            clearTimeout(submitTimer);
                            if (submitAbort === ctrl) submitAbort = null;
                            if (settled || !dialog.isConnected) return;
                            setBusy(false, '');
                            statusEl.textContent = (err && err.name === 'AbortError')
                                ? 'Request timed out. Your workspace was not changed.'
                                : (err && err.message) || 'Could not send capture to AI workspace.';
                            statusEl.hidden = false;
                        });
                    }
                    addBtn.addEventListener('click', function () { submitCapture(false); });
                    sendBtn.addEventListener('click', function () { submitCapture(true); });
                    noteInput.addEventListener('keydown', function (ev) {
                        if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey) && !sendBtn.disabled) {
                            ev.preventDefault();
                            submitCapture(true);
                        }
                    });
                    dialog.append(head, body, foot);
                    document.body.appendChild(dialog);
                    dialog.showModal();
                    noteInput.focus();
                });
            };

            if (!(window.fw && typeof window.fw.captureForAnalysis === 'function')) {
                var activePick = null;
                function finishPick(skipFocus) {
                    if (!activePick) return;
                    var prev = activePick.prev;
                    document.removeEventListener('click', onPickClick, true);
                    document.removeEventListener('keydown', onPickKey, true);
                    activePick.targets.forEach(function (entry) {
                        entry.el.classList.remove('rmw-pick-target');
                        if (entry.tab === null) entry.el.removeAttribute('tabindex');
                        else entry.el.setAttribute('tabindex', entry.tab);
                    });
                    if (activePick.bar) activePick.bar.remove();
                    activePick = null;
                    if (!skipFocus && prev && prev.isConnected && typeof prev.focus === 'function') {
                        try { prev.focus({preventScroll: true}); } catch (e) { prev.focus(); }
                    }
                }
                cancelActivePick = function () { finishPick(true); };
                window.addEventListener('pagehide', function () { finishPick(true); });
                function resolveChartTarget(el) {
                    var canvas = el.tagName === 'CANVAS'
                        ? el
                        : (Array.prototype.filter.call(el.querySelectorAll('canvas'), function (pc) {
                            return pc.width > 0 && pc.height > 0 && pc.getClientRects().length > 0;
                        })[0] || el.querySelector('canvas'));
                    if (!canvas || !canvas.width || !canvas.height) return null;
                    if (canvas.width > 4096 || canvas.height > 4096 || (canvas.width * canvas.height) > 8000000) return null;
                    var panel = canvas.closest('.fw-panel');
                    var titleEl = (panel && panel.querySelector('.fw-chart-title, .fw-panel-title, h3, h2'))
                        || (canvas.closest('.fw-section') && canvas.closest('.fw-section').querySelector('h2'));
                    var compTitle = (titleEl && titleEl.textContent.trim()) || 'Chart';
                    var h1 = document.querySelector('.fw-header h1');
                    var rptName = (h1 && h1.textContent.trim()) || reportSlug;
                    var out = document.createElement('canvas');
                    out.width = canvas.width;
                    out.height = canvas.height;
                    var ctx = out.getContext('2d');
                    if (!ctx) return null;
                    var bgEl = panel || document.body;
                    var bg = getComputedStyle(bgEl).backgroundColor;
                    if (!bg || bg === 'rgba(0, 0, 0, 0)' || bg === 'transparent') {
                        bg = getComputedStyle(document.body).backgroundColor;
                    }
                    ctx.fillStyle = (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') ? bg : '#161b22';
                    ctx.fillRect(0, 0, out.width, out.height);
                    ctx.drawImage(canvas, 0, 0);
                    var b64 = (out.toDataURL('image/png').split(',')[1]) || '';
                    if (!b64 || b64.length > 1400000 || Math.ceil(b64.length * 3 / 4) > 1048576) return null;
                    var filters = {};
                    if (window.fw && window.fw.filterEngine && typeof window.fw.filterEngine.getDatasetIds === 'function') {
                        window.fw.filterEngine.getDatasetIds().forEach(function (dsId) {
                            var st = window.fw.filterEngine.getFilterState(dsId);
                            if (st && typeof st === 'object' && Object.keys(st).length) filters[dsId] = st;
                        });
                    } else if (window._fwFilterEngine && window._fwFilterEngine._state && typeof window._fwFilterEngine._state === 'object') {
                        filters = window._fwFilterEngine._state;
                    }
                    var payload = {
                        format: 'trellum-analysis-capture',
                        version: 1,
                        image: {mime_type: 'image/png', data_base64: b64},
                        source: {
                            report_slug: reportSlug,
                            report_name: rptName,
                            url: window.location.origin + window.location.pathname,
                            component_id: canvas.id || el.id || 'chart',
                            component_title: compTitle,
                            captured_at: new Date().toISOString(),
                            source_built_at: null,
                            filters: filters
                        }
                    };
                    var fname = (reportSlug || 'report') + '-' + (payload.source.component_id || 'chart') + '.trellum-capture.json';
                    return {payload: payload, filename: fname};
                }
                function triggerPick(targetEl) {
                    var result = resolveChartTarget(targetEl);
                    finishPick(false);
                    if (!result || !result.payload.image.data_base64) return;
                    window._fwAnalysisHostDeliver(result.payload, result.filename, function () {
                        var blob = new Blob([JSON.stringify(result.payload)], {type: 'application/json'});
                        var a = document.createElement('a');
                        a.download = result.filename;
                        a.href = URL.createObjectURL(blob);
                        a.click();
                        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
                    });
                }
                function onPickClick(ev) {
                    var target = ev.target && ev.target.closest && ev.target.closest('.rmw-pick-target');
                    if (!target) return;
                    ev.preventDefault();
                    ev.stopPropagation();
                    triggerPick(target);
                }
                function onPickKey(ev) {
                    if (ev.key === 'Escape') {
                        ev.preventDefault();
                        ev.stopPropagation();
                        finishPick(false);
                        return;
                    }
                    if ((ev.key === 'Enter' || ev.key === ' ') && document.activeElement && document.activeElement.classList.contains('rmw-pick-target')) {
                        ev.preventDefault();
                        ev.stopPropagation();
                        triggerPick(document.activeElement);
                    }
                }
                function startFallbackPick() {
                    dismissCaptureToast();
                    if (activePick) finishPick(true);
                    var canvases = Array.prototype.slice.call(document.querySelectorAll('canvas')).filter(function (c) {
                        return c.width > 0 && c.height > 0 && c.getClientRects().length > 0;
                    });
                    if (!canvases.length) return;
                    var seen = [];
                    var targets = [];
                    canvases.forEach(function (c) {
                        var panel = c.closest('.fw-panel');
                        var panelCanvases = panel ? Array.prototype.filter.call(panel.querySelectorAll('canvas'), function (pc) {
                            return pc.width > 0 && pc.height > 0 && pc.getClientRects().length > 0;
                        }) : [];
                        var box = (panel && panelCanvases.length === 1)
                            ? panel
                            : (c.closest('.fw-chart-container') || panel || c);
                        if (seen.indexOf(box) >= 0) return;
                        seen.push(box);
                        targets.push({el: box, tab: box.getAttribute('tabindex')});
                        box.setAttribute('tabindex', '0');
                        box.classList.add('rmw-pick-target');
                    });
                    var bar = document.createElement('div');
                    bar.className = 'rmw-pick-bar';
                    bar.setAttribute('role', 'status');
                    var msg = document.createElement('span');
                    msg.textContent = 'Select a highlighted chart to capture for analysis';
                    var cancel = document.createElement('button');
                    cancel.type = 'button';
                    cancel.className = 'rmw-pick-cancel';
                    cancel.textContent = 'Cancel';
                    cancel.addEventListener('click', function () { finishPick(false); });
                    bar.append(msg, cancel);
                    document.body.appendChild(bar);
                    activePick = {targets: targets, bar: bar, prev: document.activeElement};
                    document.addEventListener('click', onPickClick, true);
                    document.addEventListener('keydown', onPickKey, true);
                    try { cancel.focus({preventScroll: true}); } catch (e) { cancel.focus(); }
                }
                fallbackPicker = startFallbackPick;
                window.__reportMenu.register({
                    id: 'capture-analysis', order: 25, label: 'Capture for analysis',
                    icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="14" height="12" rx="2"/><circle cx="7" cy="8" r="1.2"/><path d="M4 14l3.5-3.5 3 3 2.5-2.5L16 13"/><path d="M10 2v4m-2-2h4"/></svg>',
                    onSelect: triggerCapturePicker
                });
            }
        }).catch(function () {});
    })();

    // ── native Export forwarding ─────────────────────────────────────────
    // The framework always renders .fw-export-wrap (trellum/components/
    // header.py::ReportHeader.render_html), containing #fwExportBtn/
    // #fwExportMenu with two buttons: [data-export="png"] and
    // [data-export="pdf"], each already wired to fw.exportPNG()/
    // fw.exportPDF() (trellum/components/header.py::client_js). Rather
    // than reimplement or call into those internals, the registered items
    // below just re-click the native buttons -- whatever the framework's
    // export implementation does stays exactly as it was, we only move the
    // affordance into our own menu.
    //
    // getComputedStyle, not just "does the wrap exist": a no-export share
    // serve hides it with server-injected CSS (apps.reports.views
    // ._SHARE_HIDE_EXPORT_CSS) rather than omitting it, so "exists but
    // display:none" must read as "no export here", not "export here".
    (function detectExport() {
        var wrap = document.querySelector('.fw-export-wrap');
        if (!wrap) return;
        if (getComputedStyle(wrap).display === 'none') return;

        var exportMenu = document.getElementById('fwExportMenu');
        // We own Export now -- the framework's own button/menu would
        // otherwise sit in the header unstyled-into-consistency alongside
        // ours (or double up on the same action). Hidden, not removed: its
        // click handlers (and the buttons register()'s onSelect below
        // forwards to) stay intact.
        wrap.style.display = 'none';

        window.__reportMenu.register({
            id: 'export-pdf', order: 10, label: 'Export PDF',
            icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M11.5 2.5H5.5A1.5 1.5 0 004 4v12a1.5 1.5 0 001.5 1.5h9A1.5 1.5 0 0016 16V7z"/><path d="M11.5 2.5V7H16"/></svg>',
            onSelect: function () {
                var b = exportMenu && exportMenu.querySelector('[data-export="pdf"]');
                if (b) b.click();
            }
        });
        window.__reportMenu.register({
            id: 'export-png', order: 20, label: 'Export PNG',
            icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3.5" width="14" height="13" rx="2"/><circle cx="7.5" cy="8" r="1.3"/><path d="M4 14l3.5-3.5 3 3 2.5-2.5L17 14"/></svg>',
            onSelect: function () {
                var b = exportMenu && exportMenu.querySelector('[data-export="png"]');
                if (b) b.click();
            }
        });
        var contentKind = document.body.getAttribute('data-content-kind')
            || document.documentElement.getAttribute('data-content-kind');
        if (contentKind !== 'analysis'
                && window.fw && typeof window.fw.captureForAnalysis === 'function') {
            window.__reportMenu.register({
                id: 'capture-analysis', order: 25, label: 'Capture for analysis',
                icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="14" height="12" rx="2"/><circle cx="7" cy="8" r="1.2"/><path d="M4 14l3.5-3.5 3 3 2.5-2.5L16 13"/><path d="M10 2v4m-2-2h4"/></svg>',
                onSelect: function () {
                    var tc = document.querySelector('.rmw-cap-toast .rmw-cap-toast-close');
                    if (tc) tc.click();
                    window.fw.captureForAnalysis();
                }
            });
        }
    })();

    // Eager and synchronous: guarantees the stylesheet is already in <head>
    // before ensureButton() ever runs, whether that happens synchronously
    // above (detectExport found a visible wrap) or later, off one of the
    // other widgets' own async permission-probe callbacks.
    injectStyle();
})();

/* Authenticated report display modes.  The query string is the complete
 * state: each change reloads the current report URL, preserving every other
 * parameter and the fragment, so separate tabs remain independent.
 *
 * This lives in the frozen menu bundle so existing proxy-served reports are
 * upgraded at serve time.  It only activates on authenticated report/content
 * paths and for the three supported values. Installed report apps default to
 * monitor; shares, standalone files and ordinary browser visits without a
 * display setting keep their existing behaviour. */
(function () {
    'use strict';

    var url = new URL(window.location.href);
    var parentContext = null;
    var updateMonitorHref = null;
    try {
        if (window.parent !== window && window.parent.TrellumConsoleReportHost
                && typeof window.parent.TrellumConsoleReportHost.contextFor === 'function') {
            parentContext = window.parent.TrellumConsoleReportHost.contextFor(window);
        }
    } catch (error) {}
    var mode = url.searchParams.get('display');
    if (!mode && parentContext) mode = 'focus';
    // Home-screen manifests launch index.html without the installation page's query.
    var installedMonitor = !mode && window.parent === window
            && (window.matchMedia('(display-mode: standalone)').matches
                || window.navigator.standalone === true);
    if (installedMonitor) mode = 'monitor';
    if (mode !== 'console' && mode !== 'focus' && mode !== 'monitor') return;

    function reportContext(pathname) {
        var match = pathname.match(/^\/s\/([^/]+)\/([^/]+)\/r\/([^/]+)(?:\/|$)/);
        if (match) return { org: match[1], studio: match[2], report: match[3] };
        match = pathname.match(/^\/content\/([^/]+)\/([^/]+)\/([^/]+)\/builds\/[^/]+(?:\/|$)/);
        return match ? { org: match[1], studio: match[2], report: match[3] } : null;
    }

    var context = reportContext(url.pathname);
    if (!context) return;
    if (installedMonitor) {
        url.searchParams.set('display', mode);
        window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash);
    }
    if (parentContext && parentContext.report !== context.report) parentContext = null;
    var hostToken = (parentContext && parentContext.token)
        || url.searchParams.get('_console_host_token') || '';
    var hosted = mode === 'focus' && !!hostToken && window.parent !== window
        && (url.searchParams.get('_console_host') === '1' || !!parentContext);

    function postHost(type, detail) {
        if (!hosted) return;
        var message = detail || {};
        message.type = type;
        message.report = context.report;
        message.hostToken = hostToken;
        window.parent.postMessage(message, window.location.origin);
    }

    function postHostState(push) {
        var current = new URL(window.location.href);
        current.searchParams.delete('_console_host');
        current.searchParams.delete('_console_host_token');
        current.searchParams.set('display', 'console');
        postHost('trellum:report-state', { search: current.search, hash: current.hash, push: !!push });
    }

    var CSS = ''
        + 'body.tl-report-console .fw-container,body.tl-report-focus .fw-container,'
        + 'body.tl-report-monitor .fw-container{max-width:none}'
        + 'body.tl-report-console-pending,body.tl-report-console-mounted{padding-top:56px}'
        + 'body.tl-report-console-pending .fw-header,body.tl-report-console-mounted .fw-header{top:56px}'
        + 'body.tl-report-console-pending .fw-report-metadata,body.tl-report-console-mounted .fw-report-metadata{top:calc(var(--fw-header-h,48px) + 56px)}'
        + 'body.tl-report-console-pending .fw-anno-bar,body.tl-report-console-mounted .fw-anno-bar{top:calc(var(--fw-header-h,48px) + var(--fw-metadata-h,0px) + 56px)}'
        + 'body.tl-report-console .fw-container>.fw-filter-bar,'
        + 'body.tl-report-focus .fw-container>.fw-filter-bar{margin-left:0;margin-right:0;'
        + 'padding-left:20px;padding-right:20px;width:auto;max-width:100%}'
        + '@media(max-width:640px){body.tl-report-console .fw-container>.fw-filter-bar,'
        + 'body.tl-report-focus .fw-container>.fw-filter-bar{padding-left:14px;padding-right:14px}}'
        + 'body.tl-report-console-pending .fw-container>.fw-filter-bar,'
        + 'body.tl-report-console-mounted .fw-container>.fw-filter-bar{'
        + 'top:calc(var(--fw-sticky-offset,48px) + 56px)}'
        // Keep navigation above Options but below the report drawers at 9200.
        + 'body.tl-report-console-mounted .tl-console-header{z-index:9160}'
        + 'body.tl-report-console-mounted .tl-console-backdrop{z-index:9161}'
        + 'body.tl-report-console-mounted .tl-console-sidebar{z-index:9162}'
        + 'body.tl-report-console-mounted #assistantPanel{z-index:9200}'
        + '@media(min-width:1024px){body.tl-report-console-pending,body.tl-report-console-mounted{padding-left:var(--tl-console-width,280px)}'
        + 'body.tl-report-console-pending.tl-console-collapsed,'
        + 'body.tl-report-console-mounted.tl-console-collapsed{padding-left:64px}}'
        + '@media(max-width:767px){body.tl-report-console-mounted.tl-console-title-known:not(.tl-console-title-clipped) .fw-header-left{display:none}'
        + 'body.tl-report-console-hosted:not(.tl-console-title-clipped) .fw-header-left{display:none}'
        + 'body.tl-report-console .fw-header,body.tl-report-focus .fw-header{min-height:44px;padding:6px 12px;flex-wrap:wrap;gap:6px}'
        + 'body.tl-report-console .fw-header-left,body.tl-report-focus .fw-header-left{flex-basis:100%}'
        + 'body.tl-report-console .fw-header-right,body.tl-report-focus .fw-header-right{display:flex;align-items:center;flex:1 1 100%;min-width:0;width:100%;gap:6px;flex-wrap:nowrap}'
        + 'body.tl-report-console .fw-header-right button,body.tl-report-focus .fw-header-right button{min-height:44px}'
        + '.fw-header-right .rmw-scope-original,.fw-header-right .rmw-theme-original{display:none!important}'
        + '.rmw-mobile-scope{display:block;flex:1 1 0;width:0;height:44px}'
        + '.rmw-monitor-link{display:inline-flex;align-items:center;justify-content:center;flex:none;min-width:68px;font-size:14px;text-decoration:none;white-space:nowrap}'
        + 'body.tl-report-console .fw-help-wrap,body.tl-report-focus .fw-help-wrap{display:none!important}'
        // Hosted phone chrome is one compact row: freshness left, actions right.
        + 'body.tl-report-console .fw-report-chrome,body.tl-report-focus .fw-report-chrome{grid-template-columns:minmax(0,1fr) auto;grid-template-rows:auto;align-items:center;padding:4px 12px}'
        + 'body.tl-report-console .fw-report-chrome>.fw-report-metadata,body.tl-report-focus .fw-report-chrome>.fw-report-metadata{grid-area:1/1}'
        + 'body.tl-report-console .fw-report-chrome .fw-header-right,body.tl-report-focus .fw-report-chrome .fw-header-right{grid-area:1/2;flex:none;width:auto;min-width:0;margin-left:0}'
        + '#fwOptionsWrap{flex:0 0 auto}.fw-header-right .rmw-mobile-options{width:auto;min-width:96px;max-width:120px}'
        // Restore only the report name when two lines in the shell are insufficient.
        + 'body.tl-console-title-clipped .fw-report-chrome .fw-header-left{grid-area:2/1/3/-1;padding:4px 0}'
        + 'body.tl-console-title-clipped .fw-header-left>:not(.fw-titleblock),body.tl-console-title-clipped .fw-titleblock .fw-meta{display:none}'
        + 'body.tl-console-title-clipped .fw-header h1{white-space:normal;overflow-wrap:anywhere;font-size:16px}'
        // Annotation chips stay on one row and scroll sideways instead of wrapping.
        + 'body.tl-report-console .fw-anno-bar,body.tl-report-focus .fw-anno-bar{flex-wrap:nowrap;overflow-x:auto;overscroll-behavior-x:contain;scrollbar-width:none}'
        + 'body.tl-report-console .fw-anno-bar>*,body.tl-report-focus .fw-anno-bar>*{flex:none;white-space:nowrap}}'
        + 'body.tl-report-monitor .fw-header,body.tl-report-monitor .fw-anno-bar,'
        + 'body.tl-report-monitor .fw-filter-bar,body.tl-report-monitor #assistantLauncher,'
        + 'body.tl-report-monitor #assistantAsk,body.tl-report-monitor #assistantPill,'
        + 'body.tl-report-monitor #assistantPanel,body.tl-report-monitor .assistant-setup,'
        + 'body.tl-report-monitor .assistant-unavailable,'
        + 'body.tl-report-monitor .assistant-section-ask{display:none!important}'
        + '.tl-report-monitor-exit{position:fixed;top:calc(var(--fw-header-h,0px) + var(--fw-metadata-h,0px) + 8px);left:50%;z-index:10000;'
        + 'transform:translateX(-50%);padding:7px 12px;border:1px solid rgba(127,127,127,.45);'
        + 'border-radius:999px;background:var(--bg-card,#fff);color:var(--text-main,var(--text,#111));cursor:pointer;'
        + 'font:600 12px/1.2 var(--font-family,Inter,sans-serif);opacity:.18;transition:opacity .15s}'
        + '.tl-report-monitor-exit.is-visible,.tl-report-monitor-exit:hover,'
        + '.tl-report-monitor-exit:focus-visible{opacity:1;outline:2px solid currentColor;outline-offset:2px}'
        + '@media(hover:none){.tl-report-monitor-exit{opacity:.4}}'
        + '@media(max-width:767px){.tl-report-monitor-exit{top:auto;bottom:12px;left:auto;right:12px;transform:none}}'
        + '@media(prefers-reduced-motion:reduce){.tl-report-monitor-exit{transition:none}}'
        + '@media print{.tl-console-shell,.tl-report-monitor-exit{display:none!important}'
        + 'body.tl-report-console-pending,body.tl-report-console-mounted{padding:0!important}'
        + 'body.tl-report-console-mounted .fw-header{top:0}'
        + 'body.tl-report-console-mounted .fw-report-metadata{top:var(--fw-header-h,48px)}'
        + 'body.tl-report-console-mounted .fw-anno-bar{top:calc(var(--fw-header-h,48px) + var(--fw-metadata-h,0px))}'
        + 'body.tl-report-console-mounted .fw-container>.fw-filter-bar{'
        + 'top:var(--fw-sticky-offset,48px)}}';

    var style = document.createElement('style');
    style.id = 'tlReportDisplayStyle';
    style.textContent = CSS;
    document.head.appendChild(style);
    document.body.classList.add('tl-report-' + mode);
    if (hosted) document.body.classList.add('tl-report-console-hosted');

    function addMobileHeaderControls() {
        if (mode === 'monitor') return;
        var right = document.querySelector('.fw-header-right');
        if (!right) return;
        var scope = right.querySelector('.fw-toggle-group.fw-scope-toggle[data-toggle-id="__scope__"]');
        if (scope) {
            var scopeSelect = document.createElement('select');
            scopeSelect.className = 'rmw-mobile-scope';
            scopeSelect.setAttribute('aria-label', 'Report scope');
            var scopeButtons = scope.querySelectorAll('.fw-toggle-btn');
            for (var i = 0; i < scopeButtons.length; i++) {
                var option = document.createElement('option');
                option.value = scopeButtons[i].getAttribute('data-scope-key') || String(i);
                option.textContent = scopeButtons[i].textContent.trim();
                option.disabled = scopeButtons[i].disabled;
                scopeSelect.appendChild(option);
            }
            function syncScope() {
                var active = scope.querySelector('.fw-toggle-btn.active');
                if (!active) return;
                var buttons = scope.querySelectorAll('.fw-toggle-btn');
                for (var j = 0; j < buttons.length; j++) {
                    var value = buttons[j].getAttribute('data-scope-key') || String(j);
                    var option = scopeSelect.options[j];
                    if (option) option.disabled = buttons[j].disabled;
                    if (buttons[j] === active) scopeSelect.value = value;
                }
            }
            scopeSelect.addEventListener('change', function () {
                var buttons = scope.querySelectorAll('.fw-toggle-btn');
                for (var j = 0; j < buttons.length; j++) {
                    if ((buttons[j].getAttribute('data-scope-key') || String(j)) === scopeSelect.value) buttons[j].click();
                }
            });
            scope.addEventListener('click', syncScope);
            new MutationObserver(syncScope).observe(scope, {subtree:true, attributes:true, attributeFilter:['class','disabled']});
            syncScope();
            right.insertBefore(scopeSelect, right.firstChild);
            scope.classList.add('rmw-scope-original');
        }
        var theme = document.getElementById('fwThemeSelect');
        if (theme && document.querySelector('.rmw-mobile-options')) theme.classList.add('rmw-theme-original');
        var monitor = document.createElement('a');
        monitor.className = 'rmw-monitor-link';
        monitor.textContent = 'Monitor';
        monitor.title = 'Open monitor view';
        monitor.setAttribute('aria-label', 'Monitor');
        monitor.target = '_top';
        updateMonitorHref = function () {
            var path = window.location.pathname;
            var content = path.match(/^\/content\/([^/]+)\/([^/]+)\/([^/]+)\/builds\/[^/]+(?:\/(.*))?$/);
            if (content) path = '/s/' + content[1] + '/' + content[2] + '/r/' + content[3] + '/' + (content[4] || 'index.html');
            var next = new URL(window.location.href);
            next.pathname = path;
            next.searchParams.delete('_console_host');
            next.searchParams.delete('_console_host_token');
            next.searchParams.set('display', 'monitor');
            monitor.href = path + next.search + next.hash;
        };
        updateMonitorHref();
        if (!hosted) {
            var originalReplace = history.replaceState;
            history.replaceState = function () { originalReplace.apply(this, arguments); updateMonitorHref(); };
        }
        window.addEventListener('popstate', updateMonitorHref);
        window.addEventListener('hashchange', updateMonitorHref);
        monitor.addEventListener('click', function (event) {
            if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            if (hosted) { event.preventDefault(); postHost('trellum:report-display', {display:'monitor'}); }
        });
        right.appendChild(monitor);
    }

    /* The report URL runtime owns filter state but exposes this hook for
     * host state. Registering display here keeps console/focus/monitor in the
     * query string whenever filters, tabs or scopes rewrite the URL. */
    function preserveDisplayMode() {
        if (!window._fwUrlSync || typeof window._fwUrlSync.registerCustom !== 'function') return false;
        window._fwUrlSync.registerCustom('display', function () { return mode; });
        if (hosted) {
            window._fwUrlSync.registerCustom('_console_host', function () { return '1'; });
            window._fwUrlSync.registerCustom('_console_host_token', function () { return hostToken; });
        }
        return true;
    }
    if (!preserveDisplayMode()) {
        document.addEventListener('DOMContentLoaded', preserveDisplayMode, { once: true });
        window.addEventListener('load', preserveDisplayMode, { once: true });
    }

    function urlFor(nextMode) {
        var next = new URL(window.location.href);
        next.searchParams.set('display', nextMode);
        return next.pathname + next.search + next.hash;
    }

    function go(nextMode) {
        if (hosted) {
            if (nextMode === 'console') postHost('trellum:report-close');
            else postHost('trellum:report-display', { display: nextMode });
            return;
        }
        window.location.assign(urlFor(nextMode));
    }

    function wireDisplayControls(root) {
        var controls = root.querySelectorAll('[data-report-display]');
        for (var i = 0; i < controls.length; i++) {
            controls[i].addEventListener('click', function (event) {
                go(event.currentTarget.getAttribute('data-report-display'));
            });
        }
    }

    function loadStyle(href) {
        return new Promise(function (resolve) {
            var existing = document.querySelector('link[data-tl-console-style]');
            if (existing) { resolve(true); return; }
            var link = document.createElement('link');
            link.rel = 'stylesheet';
            link.href = href;
            link.setAttribute('data-tl-console-style', '');
            link.onload = function () { resolve(true); };
            link.onerror = function () { resolve(false); };
            document.head.appendChild(link);
        });
    }

    function loadScript(src) {
        return new Promise(function (resolve) {
            if (window.TrellumConsoleShell) { resolve(true); return; }
            var script = document.createElement('script');
            script.src = src;
            script.defer = true;
            script.onload = function () { resolve(true); };
            script.onerror = function () { resolve(false); };
            document.head.appendChild(script);
        });
    }

    function mountConsole() {
        document.body.classList.add('tl-report-console-pending');
        try {
            if (window.matchMedia('(min-width:1024px)').matches
                    && localStorage.getItem('tl-console-collapsed') === '1') {
                document.body.classList.add('tl-console-collapsed');
            }
        } catch (error) {}

        function releaseReservation() {
            document.body.classList.remove('tl-report-console-pending');
            if (!document.body.classList.contains('tl-report-console-mounted')) {
                document.body.classList.remove('tl-console-collapsed');
            }
        }

        var shellUrl = '/s/' + context.org + '/' + context.studio
            + '/api/report-shell?report=' + context.report;
        fetch(shellUrl, { credentials: 'same-origin', headers: { Accept: 'text/html' } })
            .then(function (response) {
                if (!response.ok || response.redirected) throw new Error('report shell unavailable');
                return response.text();
            })
            .then(function (html) {
                var parsed = document.createElement('template');
                parsed.innerHTML = html;
                var shell = parsed.content.querySelector('[data-console-shell]');
                if (!shell) throw new Error('report shell response missing root');
                var cssUrl = shell.getAttribute('data-console-css');
                var scriptUrl = shell.getAttribute('data-console-script');
                if (!cssUrl || !scriptUrl) throw new Error('report shell response missing assets');
                return Promise.all([loadStyle(cssUrl), loadScript(scriptUrl)])
                    .then(function (loaded) {
                        if (!loaded[0] || !loaded[1] || !window.TrellumConsoleShell
                                || typeof window.TrellumConsoleShell.init !== 'function') {
                            throw new Error('report shell assets unavailable');
                        }
                        if (typeof window.TrellumConsoleShell.prepare === 'function') {
                            window.TrellumConsoleShell.prepare(shell);
                        }
                        document.body.appendChild(shell);
                        if (typeof window._tlCheckAccessMenu === 'function'
                                && shell.querySelector('[data-console-nav-group="studio-settings"]')) {
                            window._tlCheckAccessMenu();
                        }
                        var pageTitle = shell.querySelector('[data-console-page-title]');
                        if (pageTitle && pageTitle.textContent.trim()) {
                            document.body.classList.add('tl-console-title-known');
                            if (typeof window.TrellumConsoleShell.setPageTitle === 'function') {
                                window.TrellumConsoleShell.setPageTitle(pageTitle.textContent.trim());
                            }
                        }
                        document.body.classList.add('tl-report-console-mounted');
                        document.body.classList.remove('tl-report-console-pending');
                        var reportContent = document.querySelector('.fw-container');
                        if (reportContent) reportContent.setAttribute('data-console-inert', '');
                        wireDisplayControls(shell);
                        try {
                            window.TrellumConsoleShell.init(shell);
                        } catch (error) {
                            shell.remove();
                            document.body.classList.remove(
                                'tl-report-console-mounted', 'tl-console-collapsed',
                                'tl-console-drawer-open'
                            );
                            if (reportContent) {
                                reportContent.removeAttribute('data-console-inert');
                                reportContent.removeAttribute('inert');
                            }
                            throw error;
                        }
                    });
            })
            .catch(function () {
                // Display controls in the report header still work, and no
                // partial shell is left behind to obstruct the report.
                releaseReservation();
            });
    }

    function registerDisplayItems() {
        if (!window.__reportMenu) return;
        if (mode === 'console' || hosted) {
            window.__reportMenu.register({
                id: 'display-focus', order: 80, label: 'Expand',
                icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M7.5 3H3v4.5M12.5 3H17v4.5M7.5 17H3v-4.5M12.5 17H17v-4.5"/></svg>',
                onSelect: function () { go('focus'); }
            });
        } else if (mode === 'focus') {
            window.__reportMenu.register({
                id: 'display-console', order: 80, label: 'Return to console',
                onSelect: function () { go('console'); }
            });
        }
        if (mode !== 'monitor') {
            window.__reportMenu.register({
                id: 'display-monitor', order: 90, label: 'Monitor',
                icon: '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="3.5" width="15" height="11" rx="2"/><path d="M7 17h6M10 14.5V17"/></svg>',
                onSelect: function () { go('monitor'); }
            });
        }
    }

    if (mode === 'monitor') {
        var exit = document.createElement('button');
        exit.type = 'button';
        exit.className = 'tl-report-monitor-exit';
        exit.textContent = 'Return to console';
        exit.setAttribute('aria-label', 'Exit monitor view and return to console');
        exit.title = 'Return to console (Escape)';
        exit.setAttribute('data-html2canvas-ignore', 'true');
        exit.addEventListener('click', function () { go('console'); });
        document.body.appendChild(exit);
        var revealTimer;
        function revealExit() {
            exit.classList.add('is-visible');
            window.clearTimeout(revealTimer);
            revealTimer = window.setTimeout(function () {
                if (document.activeElement !== exit) exit.classList.remove('is-visible');
            }, 1800);
        }
        document.addEventListener('pointermove', revealExit, { passive: true });
        document.addEventListener('touchstart', revealExit, { passive: true });
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape') { event.preventDefault(); go('console'); }
            else if (event.key === 'Tab') revealExit();
        });
    } else {
        registerDisplayItems();
        addMobileHeaderControls();
        if (mode === 'console') mountConsole();
    }

    if (hosted) {
        var replaceState = window.history.replaceState;
        window.history.replaceState = function () {
            replaceState.apply(window.history, arguments);
            if (updateMonitorHref) updateMonitorHref();
            postHostState(false);
        };
        window.history.pushState = function (stateObj, title, nextUrl) {
            replaceState.call(window.history, stateObj, title, nextUrl);
            if (updateMonitorHref) updateMonitorHref();
            postHostState(true);
        };
        function syncHostedLocation() {
            if (updateMonitorHref) updateMonitorHref();
            postHostState(false);
        }
        window.addEventListener('message', function (event) {
            if (event.source !== window.parent || event.origin !== window.location.origin || !event.data) return;
            if (event.data.type === 'trellum:exit-presentation') {
                document.dispatchEvent(new CustomEvent('trellum:exit-presentation'));
            } else if (event.data.type === 'trellum:sync-hash') {
                var h = typeof event.data.hash === 'string' ? event.data.hash : '';
                if (window.location.hash !== h) {
                    replaceState.call(window.history, window.history.state, '', window.location.pathname + window.location.search + h);
                    window.dispatchEvent(new HashChangeEvent('hashchange'));
                }
            }
        });
        window.addEventListener('popstate', syncHostedLocation);
        window.addEventListener('hashchange', syncHostedLocation);
        window.addEventListener('pageshow', function () {
            try {
                var restored = window.parent.TrellumConsoleReportHost.contextFor(window);
                if (!restored || restored.report !== context.report) return;
                parentContext = restored;
                hostToken = restored.token;
                preserveDisplayMode();
                postHost('trellum:report-ready');
                postHostState();
            } catch (error) {}
        });
        document.addEventListener('click', function (event) {
            var button = event.target.closest && event.target.closest('.fw-share-btn');
            if (!button) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            navigator.clipboard.writeText(window.parent.location.href).then(function () {
                button.classList.add('copied');
                window.setTimeout(function () { button.classList.remove('copied'); }, 1500);
            });
        }, true);
        document.addEventListener('click', function (event) {
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey
                    || event.shiftKey || event.altKey) return;
            var link = event.target.closest && event.target.closest('a[href]');
            if (!link || link.hasAttribute('download')) return;
            var targetName = link.getAttribute('target');
            if (targetName && targetName.toLowerCase() !== '_self') return;
            var target = new URL(link.href, window.location.href);
            if (target.origin !== window.location.origin) return;
            if (target.pathname === window.location.pathname && target.hash) return;
            var studioRoot = '/s/' + context.org + '/' + context.studio + '/';
            if (link.classList.contains('fw-back-link') || target.pathname === studioRoot) {
                event.preventDefault();
                event.stopImmediatePropagation();
                postHost('trellum:report-close');
                return;
            }
            if (target.pathname.indexOf(studioRoot + 'r/') === 0 && (/\.html?$/i.test(target.pathname) || /\/r\/[^/]+\/$/.test(target.pathname))) {
                event.preventDefault();
                event.stopImmediatePropagation();
                var openPath = /\.html?$/i.test(target.pathname) ? target.pathname : (target.pathname + 'index.html');
                postHost('trellum:report-open', {
                    url: openPath + target.search + target.hash,
                    title: link.textContent.trim()
                });
                return;
            }
            if (link.classList.contains('fw-crumb')) {
                event.preventDefault();
                event.stopImmediatePropagation();
                window.parent.location.assign(target.href);
            }
        }, true);
        postHost('trellum:report-ready');
        postHostState();
    }

})();

/* Referrer-aware back link. The breadcrumb chevron (.fw-back-link) points at
 * the studio dashboard, but when you opened this report FROM another page in
 * the same studio — Analytics, Experiments, Annotations — "back" should
 * return you there, not always to Reports. If the referrer is another page in
 * this studio that isn't itself a report, go back in history; otherwise the
 * chevron follows its href to the dashboard as before. Direct entry (no
 * referrer, a bookmark, a share link) always gets the dashboard. */
(function () {
    var back = document.querySelector('a.fw-back-link');
    if (!back) return;
    var hostedUrl = new URL(window.location.href);
    var hostToken = hostedUrl.searchParams.get('_console_host_token');
    if (window.parent !== window && hostedUrl.searchParams.get('_console_host') === '1'
            && hostToken) {
        var match = hostedUrl.pathname.match(/^\/s\/[^/]+\/[^/]+\/r\/([^/]+)(?:\/|$)/)
            || hostedUrl.pathname.match(/^\/content\/[^/]+\/[^/]+\/([^/]+)\/builds\/[^/]+(?:\/|$)/);
        if (!match) return;
        back.addEventListener('click', function (event) {
            event.preventDefault();
            window.parent.postMessage({
                type: 'trellum:report-close', report: match[1], hostToken: hostToken
            }, window.location.origin);
        });
        return;
    }
    var studio = back.getAttribute('href') || '';   // /s/<org>/<studio>/
    if (studio.charAt(0) !== '/') return;
    var base = window.location.origin + studio;      // absolute studio root
    back.addEventListener('click', function (e) {
        var ref = document.referrer;
        if (!ref || window.history.length <= 1) return;
        // Same studio, and not another report page (avoid report→report).
        if (ref.indexOf(base) === 0 && ref.indexOf(base + 'r/') !== 0) {
            e.preventDefault();
            window.history.back();
        }
    });
})();
