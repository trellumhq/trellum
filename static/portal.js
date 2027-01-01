/* Server-rendered context injected by templates/portal/index.html:
   {org, studio, prefix, user:{email,name,role,is_org_admin}, production,
    initial_view} — initial_view is "ops" on Operations, "analyses" on
   Analyses, and "reports" on the dashboard. */
var P = window.PORTAL_CTX;

/* Operations is a PAGE (studio tab bar), not a client-side view mode: the
   same template boots either surface, and this flag is what tells them
   apart. On the ops page the Cards/List toggle never renders and viewMode
   is pinned; navigating between the two surfaces is a normal page load. */
var IS_OPS_PAGE = !!(P && P.initial_view === 'ops');
var IS_ANALYSES_PAGE = !!(P && P.initial_view === 'analyses');

// Must be `let` -- pollReportRun reassigns this after a report run so
// the freshly-fetched registry (with new validation data) replaces the
// stale initial snapshot. `const` would silently throw on the reassign
// and leave the UI holding onto pre-run validation state.
// Populated by boot() from the studio registry endpoint.
let reports = [];

/* Studio-scoped API paths live under P.prefix (/s/<org>/<studio>);
   global ones (/api/version, /api/me*, /api/assistant/*) do not. */
function apiUrl(path) { return (P && P.prefix ? P.prefix : '') + path; }

/* Reports opened from the catalog retain the console shell. URL handles an
   existing query string and fragment without string-splitting edge cases. */
function consoleReportUrl(path) {
    var url = new URL(path, window.location.href);
    url.searchParams.set('display', 'console');
    return url.pathname + url.search + url.hash;
}

/* apiFetch for a studio-scoped path — resolves it under P.prefix first. */
function studioFetch(path, options) { return apiFetch(apiUrl(path), options); }

function getCookie(name) {
    var m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
    return m ? decodeURIComponent(m[1]) : '';
}

function apiFetch(url, options) {
    options = options || {};
    options.headers = options.headers || {};
    options.credentials = 'same-origin';
    var method = (options.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') {
        options.headers['X-CSRFToken'] = getCookie('csrftoken');
    }
    return fetch(url, options).then(function(resp) {
        if (resp.status === 401 && options.redirect !== 'error') {
            window.location = '/login';
        }
        return resp;
    });
}

function boundedFetch(url, options, timeoutMs) {
    var controller = new AbortController();
    var timer = setTimeout(function() { controller.abort(); }, timeoutMs || 8000);
    var outer = options && options.signal;
    if (outer) {
        if (outer.aborted) controller.abort();
        else outer.addEventListener('abort', function() { controller.abort(); });
    }
    options = Object.assign({}, options || {}, { signal: controller.signal });
    function finish() { clearTimeout(timer); }
    return apiFetch(url, options).then(function(response) {
        if (!response.body) finish();
        ['json', 'text', 'arrayBuffer', 'blob', 'formData'].forEach(function(method) {
            if (typeof response[method] !== 'function') return;
            var consume = response[method].bind(response);
            response[method] = function() { return consume().finally(finish); };
        });
        return response;
    }, function(error) {
        finish();
        throw error;
    });
}

let activeFolder = localStorage.getItem('trellum_portal_tab') || 'all';
let searchQuery = '';
/* The dashboard only knows cards/list now; a stored 'ops'/'health'/'chat'
   from before Operations became its own page falls back to the list default. */
let viewMode = IS_OPS_PAGE ? 'ops'
    : (localStorage.getItem('trellum_portal_view') === 'cards' ? 'cards' : 'list');
let sortCol = localStorage.getItem('trellum_portal_sort_col') || 'last_run';
let sortAsc = localStorage.getItem('trellum_portal_sort_asc') !== null
    ? localStorage.getItem('trellum_portal_sort_asc') === 'true' : true;
let cardSortCol = localStorage.getItem('trellum_portal_card_sort') || 'priority';
// Server-rendered production flag (P.production).
// Gates dev-only affordances (cached-only runs).
const IS_PRODUCTION = !!(P && P.production);
const IS_LOCAL = !IS_PRODUCTION;
var _runningSet = {};

/* ── Error log (session-scoped, seeded from persisted last_error) ── */
var _errorLog = [];
function _seedErrorLog() {
    _errorLog = [];
    reports.forEach(function(r) {
        if (r.last_error) {
            _errorLog.push({
                timestamp: r.last_run || new Date().toISOString(),
                slug: r.slug,
                name: r.name,
                message: r.last_error
            });
        }
    });
    _errorLog.sort(function(a, b) { return new Date(b.timestamp) - new Date(a.timestamp); });
}

/* Registry entries always carry the current studio's slug, so this list is
   normally a single value and renderStudioPills() hides the bar entirely. */
var _allStudios = [];
var activeStudios = new Set();
function _initStudios() {
    _allStudios = reports.map(function(r) { return r.studio; }).filter(Boolean)
        .filter(function(v, i, a) { return a.indexOf(v) === i; });
    var _savedStudios = (function() {
        try { return JSON.parse(localStorage.getItem('trellum_portal_studios')); } catch(e) { return null; }
    })();
    activeStudios = new Set(_savedStudios && _savedStudios.length ? _savedStudios : _allStudios);
}

const CLOCK_SVG = '<svg viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zm1-12a1 1 0 10-2 0v4a1 1 0 00.293.707l2.828 2.829a1 1 0 101.415-1.415L11 9.586V6z" clip-rule="evenodd"/></svg>';


const STAR_FILLED = '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M9.049 2.927c.3-.921 1.603-.921 1.902 0l1.07 3.292a1 1 0 00.95.69h3.462c.969 0 1.371 1.24.588 1.81l-2.8 2.034a1 1 0 00-.364 1.118l1.07 3.292c.3.921-.755 1.688-1.54 1.118l-2.8-2.034a1 1 0 00-1.175 0l-2.8 2.034c-.784.57-1.838-.197-1.539-1.118l1.07-3.292a1 1 0 00-.364-1.118L2.98 8.72c-.783-.57-.38-1.81.588-1.81h3.461a1 1 0 00.951-.69l1.07-3.292z"/></svg>';
const STAR_EMPTY = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M9.049 2.927c.3-.921 1.603-.921 1.902 0l1.07 3.292a1 1 0 00.95.69h3.462c.969 0 1.371 1.24.588 1.81l-2.8 2.034a1 1 0 00-.364 1.118l1.07 3.292c.3.921-.755 1.688-1.54 1.118l-2.8-2.034a1 1 0 00-1.175 0l-2.8 2.034c-.784.57-1.838-.197-1.539-1.118l1.07-3.292a1 1 0 00-.364-1.118L2.98 8.72c-.783-.57-.38-1.81.588-1.81h3.461a1 1 0 00.951-.69l1.07-3.292z"/></svg>';
const FOLDER_SVG = '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M2 6a2 2 0 012-2h5l2 2h5a2 2 0 012 2v6a2 2 0 01-2 2H4a2 2 0 01-2-2V6z"/></svg>';
const SEARCH_SVG = '<svg viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M8 4a4 4 0 100 8 4 4 0 000-8zM2 8a6 6 0 1110.89 3.476l4.817 4.817a1 1 0 01-1.414 1.414l-4.816-4.816A6 6 0 012 8z" clip-rule="evenodd"/></svg>';
const PLAY_SVG = '<svg viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zM9.555 7.168A1 1 0 008 8v4a1 1 0 001.555.832l3-2a1 1 0 000-1.664l-3-2z" clip-rule="evenodd"/></svg>';
/* Trigger for the Deliveries drawer (static/report_delivery.js) — the
   same icons report pages use for their header button. Empty/filled is the
   same on/off shape-change pattern as the favorite star: filled + accent
   tint + a count badge is "you have schedules here", same as a filled star
   is "you favorited this". */
const ENVELOPE_SVG = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4.5" width="16" height="11" rx="2"/><path d="M2.6 5.5l7.4 5.8 7.4-5.8"/></svg>';
const ENVELOPE_FILLED_SVG = '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M2 5.6a1.6 1.6 0 011.6-1.6h12.8A1.6 1.6 0 0118 5.6v.3l-8 5.4-8-5.4v-.3z"/><path d="M2 7.7v6.7a1.6 1.6 0 001.6 1.6h12.8a1.6 1.6 0 001.6-1.6V7.7l-7.6 5.14a.8.8 0 01-.8 0L2 7.7z"/></svg>';
const EYE_OFF_SVG = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M8.2 4.2A6.8 6.8 0 0110 4c4 0 7 4 7 6a7.9 7.9 0 01-1.6 2.3M5 5.7C3.1 7 2 8.8 2 10c0 2 3 6 8 6a7 7 0 003-.7"/><path d="M8.6 8.6a2 2 0 002.8 2.8"/><path d="M3 3l14 14"/></svg>';

/* ── Favorites (server-side, per user; /api/me/favorites) ── */
var _favSlugs = new Set();      /* slugs favorited in THIS studio */
var _favIds = {};               /* slug -> report_id */
var _favoritesReady = false;
var _favoritesFailed = false;

function isFav(slug) { return _favSlugs.has(slug); }

function _catalogFavorites(rows) {
    rows.forEach(function(r) {
        if (typeof r.favorite !== 'boolean') return;
        if (r.favorite) _favSlugs.add(r.slug); else _favSlugs.delete(r.slug);
        _favIds[r.slug] = r.id;
    });
}

function _favReportId(slug) {
    if (_favIds[slug] != null) return _favIds[slug];
    var r = reports.find(function(x) { return x.slug === slug; });
    return r && r.id != null ? r.id : null;
}

function loadFavorites() {
    return boundedFetch('/api/me/favorites')
        .then(function(r) { if (!r.ok) throw new Error('Favorites request failed'); return r.json(); })
        .then(function(data) {
            _favSlugs = new Set();
            (data.favorites || []).forEach(function(f) {
                if (P && f.org_slug === P.org.slug && f.studio_slug === P.studio.slug) {
                    _favSlugs.add(f.slug);
                    _favIds[f.slug] = f.report_id;
                }
            });
            reports.forEach(function(row) {
                // The global feed intentionally omits hidden/expired rows.
                if (row.hidden || row.expired) {
                    if (row.favorite) _favSlugs.add(row.slug); else _favSlugs.delete(row.slug);
                } else row.favorite = _favSlugs.has(row.slug);
            });
            _favoritesReady = true;
            _favoritesFailed = false;
        })
        .catch(function() { _favoritesReady = false; _favoritesFailed = true; });
}

/* ── Envelope state (server-side, per user; /api/my-subscriptions) ──
   "Subscribed" = this user has an active email schedule on the report --
   same rule static/report_delivery.js uses for the report-page header
   button. Contract: {"reports": {"<slug>": {"schedules": <count>}}},
   sparse (a report with nothing set up is simply absent). */
var _subSlugs = new Set();
var _subCounts = {};   /* slug -> schedule count, only for slugs in _subSlugs */

function isSubscribed(slug) { return _subSlugs.has(slug); }
function subCount(slug) { return _subCounts[slug] || 0; }

function loadSubscriptions() {
    return boundedFetch(apiUrl('/api/my-subscriptions'))
        .then(function(r) { return r.ok ? r.json() : { reports: {} }; })
        .then(function(data) {
            _subSlugs = new Set();
            _subCounts = {};
            var byReport = data.reports || {};
            Object.keys(byReport).forEach(function(slug) {
                var count = byReport[slug].schedules || 0;
                if (count > 0) {
                    _subSlugs.add(slug);
                    _subCounts[slug] = count;
                }
            });
        })
        .catch(function() {});
}

/* The drawer (static/report_delivery.js) fires this on load and after any
   mutation -- keeps the dashboard's envelope in sync with the drawer's own
   state without a second network round trip per change. */
window.addEventListener('rdw:subscription-change', function(e) {
    var detail = e.detail || {};
    if (!detail.slug) return;
    if (detail.subscribed) {
        _subSlugs.add(detail.slug);
        _subCounts[detail.slug] = detail.count || 0;
    } else {
        _subSlugs.delete(detail.slug);
        delete _subCounts[detail.slug];
    }
    render();
});

/* One-time migration of the legacy localStorage favorites list. */
function migrateLegacyFavorites() {
    var raw = localStorage.getItem('trellum_portal_favs');
    if (raw === null) return Promise.resolve();
    var legacy = null;
    try { legacy = JSON.parse(raw); } catch (e) { legacy = null; }
    if (!Array.isArray(legacy) || legacy.length === 0) {
        localStorage.removeItem('trellum_portal_favs');
        return Promise.resolve();
    }
    return boundedFetch('/api/me/favorites/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slugs: legacy })
    }, 8000).then(function(r) {
        if (r.ok) localStorage.removeItem('trellum_portal_favs');
    }).catch(function() {});
}

function toggleFav(slug) {
    var id = _favReportId(slug);
    if (id == null) {
        showToast('Cannot favorite ' + slug + ' (unknown report id)', 'error');
        return;
    }
    var wasFav = _favSlugs.has(slug);
    var row = reports.find(function(r) { return r.slug === slug; });
    if (row) row.favorite = !wasFav;
    /* Optimistic: flip locally, re-render, roll back if the server refuses. */
    if (wasFav) _favSlugs.delete(slug);
    else { _favSlugs.add(slug); _favIds[slug] = id; }
    render();
    apiFetch('/api/me/favorites/' + id, { method: wasFav ? 'DELETE' : 'PUT' })
        .then(function(r) {
            if (r.ok) return;
            if (row) row.favorite = wasFav;
            if (wasFav) _favSlugs.add(slug); else _favSlugs.delete(slug);
            showToast('Failed to update favorites', 'error');
            render();
        })
        .catch(function() {
            if (row) row.favorite = wasFav;
            if (wasFav) _favSlugs.add(slug); else _favSlugs.delete(slug);
            showToast('Failed to update favorites', 'error');
            render();
        });
}

/* ── Helpers ── */
function relativeTime(iso) {
    if (!iso) return 'Never';
    const diff = (Date.now() - new Date(iso).getTime()) / 1000;
    if (diff < 60) return 'Just now';
    if (diff < 3600) return Math.floor(diff / 60) + ' min ago';
    if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
    return Math.floor(diff / 86400) + 'd ago';
}
function cronLabel(cron) {
    if (!cron) return '';
    var parts = cron.split(' ');
    if (parts.length < 5) return cron;
    var m = parts[0], h = parts[1], dom = parts[2], mon = parts[3], dow = parts[4];
    if (m.startsWith('*/')) return 'Every ' + m.slice(2) + ' min';
    if (/^\d+$/.test(m) && h.startsWith('*/')) return 'Every ' + h.slice(2) + 'h';
    if (/^\d+$/.test(m) && h === '*') return 'Hourly';
    if (/^\d+$/.test(m) && /^\d+$/.test(h) && dom === '*' && mon === '*') {
        if (dow === '*') return 'Daily';
        return 'Weekly';
    }
    if (/^\d+$/.test(m) && /^\d+$/.test(h) && /^\d+$/.test(dom)) return 'Monthly';
    return cron;
}
function esc(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; }
function escAttr(s) { return esc(s).replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
/* What the Reports dashboard shows. The generated metrics report
   (apps.reports.metrics_catalog.is_generated_metrics_report, flagged
   `metrics_report` in the registry payload) is the build behind the Metrics
   page's charts, not a report anyone wrote — it belongs on that page, not as
   a card among the hand-written ones. Operations keeps using `reports`
   directly: it still has to be runnable, schedulable and diagnosable there. */
function dashboardReports() {
    return reports.filter(function(r) {
        return !r.metrics_report && (r.kind || 'report') === (IS_ANALYSES_PAGE ? 'analysis' : 'report');
    });
}

function getCategories() {
    const cats = new Map();
    dashboardReports().forEach(r => {
        const c = r.category || 'Uncategorized';
        cats.set(c, (cats.get(c) || 0) + 1);
    });
    return cats;
}

/* The one local search, for the catalog and Operations alike: name,
   description, tags, category, studio and slug, as the server's search covers. */
function matchesSearch(r, q) {
    if (!q) return true;
    return [r.name, r.description, (r.tags || []).join(' '), r.category, r.studio, r.slug]
        .map(function(part) { return part || ''; }).join(' ').toLowerCase().includes(q);
}

/* A row whose output is not known yet (no worker observation) is still
   offered for opening: the report page answers for itself. */
function canOpen(r) { return r.has_output !== false && !r.hidden && !r.expired; }

/* ── Recent reports (localStorage) ── */
function getRecent() {
    try { return JSON.parse(localStorage.getItem('trellum_portal_recent') || '[]'); }
    catch { return []; }
}
function trackRecent(slug) {
    var recent = getRecent();
    recent = recent.filter(function(s) { return s !== slug; });
    recent.unshift(slug);
    if (recent.length > 8) recent = recent.slice(0, 8);
    localStorage.setItem('trellum_portal_recent', JSON.stringify(recent));
}

/* ── Studio filter rendering ── */
function renderStudioPills() {
    var el = document.getElementById('studioFilters');
    if (_allStudios.length <= 1) {
        document.getElementById('studioBar').style.display = 'none';
        return;
    }
    var allActive = activeStudios.size >= _allStudios.length;
    var html = '<button class="studio-pill' + (allActive ? ' active' : '') + '" data-studio="__all__">All</button>';
    _allStudios.forEach(function(s) {
        html += '<button class="studio-pill' + (activeStudios.has(s) ? ' active' : '') + '" data-studio="' + escAttr(s) + '">'
            + esc(s.toUpperCase()) + '</button>';
    });
    el.innerHTML = html;
}

/* ── Summary bar HTML ── */
/* Cards/List toggle: same icons the shell carried before the toggle moved
   into the launcher's own summary bar. Wired by the [data-setview]
   delegate — this HTML is rebuilt on every render(). */
var CARDS_ICON_SVG = '<svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path d="M3 4a1 1 0 011-1h4a1 1 0 011 1v4a1 1 0 01-1 1H4a1 1 0 01-1-1V4zm8 0a1 1 0 011-1h4a1 1 0 011 1v4a1 1 0 01-1 1h-4a1 1 0 01-1-1V4zM3 12a1 1 0 011-1h4a1 1 0 011 1v4a1 1 0 01-1 1H4a1 1 0 01-1-1v-4zm8 0a1 1 0 011-1h4a1 1 0 011 1v4a1 1 0 01-1 1h-4a1 1 0 01-1-1v-4z"/></svg>';
var LIST_ICON_SVG = '<svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" d="M3 4a1 1 0 011-1h12a1 1 0 010 2H4a1 1 0 01-1-1zm0 4a1 1 0 011-1h12a1 1 0 010 2H4a1 1 0 01-1-1zm0 4a1 1 0 011-1h12a1 1 0 010 2H4a1 1 0 01-1-1zm0 4a1 1 0 011-1h12a1 1 0 010 2H4a1 1 0 01-1-1z" clip-rule="evenodd"/></svg>';

function viewToggleHtml() {
    return '<div class="view-toggle" role="group" aria-label="View mode">'
        + '<button class="view-btn' + (viewMode === 'cards' ? ' active' : '') + '" data-setview="cards" title="Card view" aria-label="Card view">' + CARDS_ICON_SVG + '</button>'
        + '<button class="view-btn' + (viewMode === 'list' ? ' active' : '') + '" data-setview="list" title="List view" aria-label="List view">' + LIST_ICON_SVG + '</button>'
        + '</div>';
}

function renderSearchFeedback(total, q) {
    return '<div class="summary-search-row"><span class="summary-search">' + SEARCH_SVG
        + ' Found <strong>' + total + '</strong> report' + (total !== 1 ? 's' : '')
        + ' matching "' + esc(q) + '"'
        + '<span class="search-clear" data-clear-search>Clear</span></span></div>';
}

function renderSummary() {
    var html = '<div class="summary-bar">';

    // The right-aligned cluster: sort control (cards only) + the error-log
    // button + the Cards/List toggle. The error-log button used to be a
    // permanent fixture of the global shell (visible on pages it could never
    // affect, since its data is client-state populated only while rendering
    // this view) -- it lives here now, beside the other surface-specific
    // controls (ui-consistency-punchlist.md item 3). The Analytics link that
    // used to sit here is a tab in the studio tab bar now
    // (templates/_studio_nav.html), gated server-side on the same
    // developer/admin role this file used to check.
    var rightHtml = '<span class="summary-sort">';
    if (viewMode === 'cards') {
        rightHtml += '<label class="card-sort-label" for="cardSortSelect"><span>Sort</span>'
            + '<select class="card-sort-select" id="cardSortSelect">'
            + '<option value="priority"' + (cardSortCol === 'priority' ? ' selected' : '') + '>Priority</option>'
            + '<option value="name"' + (cardSortCol === 'name' ? ' selected' : '') + '>Name</option>'
            + '<option value="last_run"' + (cardSortCol === 'last_run' ? ' selected' : '') + '>Last Updated</option>'
            + '<option value="status"' + (cardSortCol === 'status' ? ' selected' : '') + '>Status</option>'
            + '</select></label>';
    } else if (viewMode === 'list') {
        rightHtml += '<label class="list-sort-label"><span>Sort</span>'
            + '<select class="list-sort-select" id="listSortSelect">'
            + '<option value="name"' + (sortCol === 'name' ? ' selected' : '') + '>Name</option>'
            + '<option value="category"' + (sortCol === 'category' ? ' selected' : '') + '>Category</option>'
            + '<option value="studio"' + (sortCol === 'studio' ? ' selected' : '') + '>Studio</option>'
            + '<option value="status"' + (sortCol === 'status' ? ' selected' : '') + '>Status</option>'
            + (IS_ANALYSES_PAGE ? '' : '<option value="schedule"' + (sortCol === 'schedule' ? ' selected' : '') + '>Schedule</option>')
            + '<option value="last_run"' + (sortCol === 'last_run' ? ' selected' : '') + '>Last updated</option>'
            + '</select></label>'
            + '<button class="list-sort-direction" id="listSortDirection" aria-label="Reverse sort order" title="Reverse sort order">'
            + (sortAsc ? '↑' : '↓') + '</button>';
    }
    rightHtml += '</span>';
    if (IS_ANALYSES_PAGE && P && P.user && (P.user.role === 'developer' || P.user.role === 'admin')) {
        rightHtml += '<a class="ui-btn primary" id="createAnalysisBtn" href="' + escAttr(P.prefix + '/chat?intent=analysis') + '" data-console-nav>Create analysis</a>';
    }
    rightHtml += '<button class="shell-icon-btn" id="errorLogBtn" data-error-log-toggle aria-controls="errorLogDrawer"'
        + ' title="Error log" aria-label="Error log">'
        + '<svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" d="M18 10a8 8 0 11-16 0 8 8 0 0116 0zm-7 4a1 1 0 11-2 0 1 1 0 012 0zm-1-9a1 1 0 00-1 1v4a1 1 0 102 0V6a1 1 0 00-1-1z" clip-rule="evenodd"/></svg>'
        + '<span class="error-log-badge" id="errorLogBadge" style="display:none">0</span>'
        + '</button>';
    rightHtml += viewToggleHtml();
    html += '<span class="summary-right">' + rightHtml + '</span>';

    html += '</div>';
    return html;
}

/* ── URL state for deep linking ── */
function syncToUrl() {
    if (window.TrellumConsoleReportHost && window.TrellumConsoleReportHost.isActive()) return;
    var params = new URLSearchParams();
    if (activeFolder !== 'all') params.set('tab', activeFolder);
    if (searchQuery) params.set('q', searchQuery);
    /* Only the launcher's own cards/list state belongs in the URL — the ops
       surface IS its URL (/operations), so it never writes a view param. */
    if (viewMode === 'list') params.set('view', 'list');
    if (sortCol !== 'last_run') params.set('sort', sortCol);
    if (!sortAsc) params.set('asc', '0');
    if (activeStudios.size < _allStudios.length && _allStudios.length > 1) {
        params.set('studio', Array.from(activeStudios).join(','));
    }
    if (cardSortCol !== 'priority') params.set('csort', cardSortCol);
    var qs = params.toString();
    var nextUrl = location.pathname + (qs ? '?' + qs : '');
    var state = Object.assign({}, history.state || {});
    if (!IS_OPS_PAGE) {
        state.tlCatalogNavigation = { url: nextUrl, index: _catalogIndex };
        if (state.tlConsoleCatalog) state.tlConsoleCatalog = Object.assign({}, state.tlConsoleCatalog, { url: nextUrl });
    }
    history.replaceState(state, '', nextUrl);
    if (!IS_OPS_PAGE) _catalogHere = location.href;
}
function readFromUrl() {
    var params = new URLSearchParams(location.search);
    if (params.has('tab')) activeFolder = params.get('tab');
    if (params.has('q')) {
        searchQuery = params.get('q');
        document.getElementById('searchInput').value = searchQuery;
    }
    if (params.has('view') && !IS_OPS_PAGE) {
        /* ?view=ops / ?view=health never reach this code: the dashboard view
           redirects them to the Operations page server-side. */
        var v = params.get('view');
        if (v === 'cards' || v === 'list') viewMode = v;
    }
    if (params.has('sort')) {
        var validCols = ['name','category','studio','status','schedule','last_run'];
        var s = params.get('sort');
        if (validCols.indexOf(s) >= 0) sortCol = s;
    }
    if (params.has('asc')) sortAsc = params.get('asc') !== '0';
    if (params.has('studio')) {
        var vals = params.get('studio').split(',').filter(function(v) { return _allStudios.indexOf(v) >= 0; });
        if (vals.length > 0) activeStudios = new Set(vals);
    }
    if (params.has('csort')) {
        var validCardSorts = ['priority','name','last_run','status'];
        var cs = params.get('csort');
        if (validCardSorts.indexOf(cs) >= 0) cardSortCol = cs;
    }
}

/* ── Card sort helper ── */
function sortCardsPool(arr) {
    if (cardSortCol === 'priority') return arr;
    var copy = arr.slice();
    copy.sort(function(a, b) {
        var va, vb;
        if (cardSortCol === 'name') {
            va = (a.name || '').toLowerCase();
            vb = (b.name || '').toLowerCase();
            return va.localeCompare(vb);
        }
        if (cardSortCol === 'last_run') {
            va = a.last_run ? new Date(a.last_run).getTime() : 0;
            vb = b.last_run ? new Date(b.last_run).getTime() : 0;
            return vb - va;
        }
        if (cardSortCol === 'status') {
            var order = { success: 0, error: 1, not_run: 2 };
            va = order[a.last_status] !== undefined ? order[a.last_status] : 3;
            vb = order[b.last_status] !== undefined ? order[b.last_status] : 3;
            return va - vb;
        }
        return 0;
    });
    return copy;
}

/* The star, shared by the card and list renderers. The document-level
   [data-fav] delegate wires the click wherever this lands. */
function favBtnHtml(slug) {
    var fav = isFav(slug);
    return '<button class="fav-btn' + (fav ? ' is-fav' : '') + '" data-fav="' + slug + '" title="'
        + (fav ? 'Remove from favorites' : 'Add to favorites') + '">'
        + (fav ? STAR_FILLED : STAR_EMPTY)
        + '</button>';
}

/* Opens the Deliveries drawer (static/report_delivery.js) for one
   report. The document-level [data-email] delegate wires the click. */
function emailBtnHtml(slug) {
    var subscribed = isSubscribed(slug);
    var count = subCount(slug);
    var title = subscribed
        ? 'Deliveries (' + count + ' schedule' + (count === 1 ? '' : 's') + ')'
        : 'Deliveries';
    return '<button class="email-btn' + (subscribed ? ' is-subscribed' : '') + '" data-email="' + slug + '" title="' + title + '" aria-label="' + title + '">'
        + (subscribed ? ENVELOPE_FILLED_SVG : ENVELOPE_SVG)
        + (subscribed ? '<span class="email-count">' + count + '</span>' : '')
        + '</button>';
}

/* ── View analytics meta line + stale badge (internal planning#4) ── */
function viewsMetaText(r) {
    const views = r.views_30d || 0;
    if (!r.last_viewed) return 'not viewed yet';
    return 'last viewed ' + relativeTime(r.last_viewed) + ' · ' + views + ' view' + (views === 1 ? '' : 's') + ' (30d)';
}

function staleBadgeHtml(r) {
    if (!r.stale) return '';
    return '<span class="ui-badge info" title="Built recently, but no one has viewed it yet">'
        + EYE_OFF_SVG + 'unseen</span>';
}

function refreshPausedBadgeHtml(r) {
    if (!r.refresh_suspended_at) return '';
    var d = new Date(r.refresh_suspended_at);
    var when = isNaN(d.getTime()) ? r.refresh_suspended_at : d.toLocaleDateString();
    return '<span class="ui-badge info" title="'
        + escAttr('Scheduled refreshes paused on ' + when
            + ' because nobody viewed this report. A developer can resume them in Operations.')
        + '">Auto-refresh paused</span>';
}

/* A report that runs live queries when opened — data is fetched at view time,
   not baked into the last build. The pulsing dot separates it from a normal
   status badge. Server-gated: r.live is already false when the org disabled
   live queries (apps/reports/scan.py), so this never has to re-check policy. */
function liveChipHtml(r) {
    if (!r.live) return '';
    return '<span class="live-chip" title="Runs live queries when opened — data is fetched at view time, not from the last build">'
        + '<span class="live-dot"></span>Live</span>';
}

function availabilityBadgesHtml(r) {
    var html = '';
    if (r.hidden) html += '<span class="ui-badge info" title="Hidden in the repository">Hidden</span> ';
    if (r.expired) html += '<span class="ui-badge warn" title="The saved availability cutoff has passed">Expired</span> ';
    if (r.data_expired_at) html += '<span class="ui-badge warn" title="Built output was removed by retention">Data expired</span> ';
    if (r.disabled) html += '<span class="ui-badge info" title="Builds are disabled">Disabled</span> ';
    return html;
}

/* ── Card HTML ── */
function cardHtml(r) {
    const disabled = !canOpen(r);
    const entry = r.html_entry || 'index.html';
    const href = disabled ? '#' : consoleReportUrl(apiUrl('/r/' + r.slug + '/' + (r.native ? '' : entry)));
    const cls = disabled ? ' disabled' : '';
    const tags = (r.tags || []).map(function(t) {
        return '<span class="tag" data-tag="' + escAttr(t) + '">' + esc(t) + '</span>';
    }).join('');
    const dot = statusDot(r);

    var runBtn = '';

    return '<a class="card' + cls + '" href="' + href + '" data-slug="' + escAttr(r.slug) + '"'
        + ' data-console-report-title="' + escAttr(r.name) + '"'
        + (disabled ? ' aria-disabled="true"' : '') + '>'
        + '<div class="card-top">'
        +   '<div class="card-name">' + esc(r.name) + '</div>'
        +   '<div class="card-actions">'
        +     runBtn
        +     (r.native ? '' : emailBtnHtml(r.slug))
        +     favBtnHtml(r.slug)
        +     '<div class="card-status ' + dot.cls + '"' + (dot.title ? ' title="' + escAttr(dot.title) + '"' : '') + '></div>'
        +   '</div>'
        + '</div>'
        + '<div class="card-desc ui-desc-clamp">' + esc(r.description || '') + '</div>'
        + '<div class="card-meta">'
        +   availabilityBadgesHtml(r)
        +   liveChipHtml(r)
        +   (r.studio ? '<span class="studio-badge">' + r.studio.toUpperCase() + '</span>' : '')
        +   tags
        +   staleBadgeHtml(r)
        +   refreshPausedBadgeHtml(r)
        + '</div>'
        + '<div class="card-footer">'
        +   '<span>' + (r.native ? (r.kind === 'analysis' ? 'Frozen analysis version' : 'Frozen report version') : r.last_run ? 'Updated ' + relativeTime(r.last_run) : 'Not yet run') + '</span>'
        +   '<span>' + cronLabel(r.schedule) + '</span>'
        + '</div>'
        + '<div class="card-views">' + esc(viewsMetaText(r)) + '</div>'
        + '</a>';
}

/* ── List / table HTML ── */
function statusLabel(s) {
    var labels = { native: 'Available in portal', success: 'Success', error: 'Error', not_run: 'Not run', waiting: 'Needs setup' };
    return labels[s] || s;
}

/* "Data source '<name>': <message>" -- the attribution the runner puts above
   a build error that a source check explains. */
function sourceFailure(text) {
    var m = /^Data source '([^']+)':\s*(.*)$/.exec((text || '').split('\n')[0]);
    return m ? { name: m[1], message: m[2] } : null;
}

/* The one status dot for cards and the list. Amber when the report is held
   on a data source, or is built but its source fails now (the build still
   serves); red for a failure of the build itself; grey never built; green. */
function statusDot(r) {
    if (r.native) return {cls: r.has_output ? 'success' : 'not_run', label: r.has_output ? 'Available in portal' : (r.kind === 'analysis' ? 'Analysis version unavailable' : 'Report version unavailable'), title: r.kind === 'analysis' ? 'Frozen analysis version' : 'Frozen report version'};
    var status = r.last_status || 'not_run';
    if (r.waiting) {
        return { cls: 'waiting', label: 'Needs setup',
                 title: 'Waiting for data source ' + (r.blocked_by || []).join(', ') };
    }
    if (r.has_output && r.failing_source) {
        var built = r.last_built_at || r.last_run;
        return { cls: 'waiting', label: 'Source failing',
                 title: 'Data source ' + r.failing_source.name + ' failing since '
                     + (r.failing_source.since ? relativeTime(r.failing_source.since) : 'its last check')
                     + (built ? ' — showing the build from ' + new Date(built).toLocaleDateString() : '') };
    }
    if (status === 'error') {
        var f = sourceFailure(r.last_error);
        return { cls: 'error', label: f ? 'Error · data source ' + f.name : 'Error',
                 title: r.last_error ? r.last_error.substring(0, 300) : '' };
    }
    return { cls: status, label: statusLabel(status), title: '' };
}

function sortReports(arr) {
    var copy = arr.slice();
    copy.sort(function(a, b) {
        var va, vb;
        if (sortCol === 'name') {
            va = (a.name || '').toLowerCase();
            vb = (b.name || '').toLowerCase();
            return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
        }
        if (sortCol === 'category') {
            va = (a.category || '').toLowerCase();
            vb = (b.category || '').toLowerCase();
            return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
        }
        if (sortCol === 'studio') {
            va = (a.studio || '').toLowerCase();
            vb = (b.studio || '').toLowerCase();
            return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
        }
        if (sortCol === 'status') {
            var order = { success: 0, error: 1, not_run: 2 };
            va = order[a.last_status] !== undefined ? order[a.last_status] : 3;
            vb = order[b.last_status] !== undefined ? order[b.last_status] : 3;
            return sortAsc ? va - vb : vb - va;
        }
        if (sortCol === 'schedule') {
            va = a.schedule || '';
            vb = b.schedule || '';
            return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
        }
        if (sortCol === 'last_run') {
            va = a.last_run ? new Date(a.last_run).getTime() : 0;
            vb = b.last_run ? new Date(b.last_run).getTime() : 0;
            return sortAsc ? va - vb : vb - va;
        }
        return 0;
    });
    return copy;
}

function thHtml(col, label) {
    var cls = sortCol === col ? ' sorted' : '';
    var arrow = sortCol === col ? (sortAsc ? '&#9650;' : '&#9660;') : '&#9650;';
    return '<th class="' + cls + '" data-sort="' + col + '">' + label + '<span class="sort-arrow">' + arrow + '</span></th>';
}

function listTableHtml(groups) {
    var html = '<div class="list-view"><table class="list-table"><thead><tr>';
    html += '<th class="list-fav" aria-label="Favorite"></th>';
    html += '<th class="list-email" aria-label="Deliveries"></th>';
    html += thHtml('name', IS_ANALYSES_PAGE ? 'Analysis' : 'Report');
    html += thHtml('category', 'Category');
    html += thHtml('studio', 'Studio');
    html += thHtml('status', 'Status');
    if (!IS_ANALYSES_PAGE) html += thHtml('schedule', 'Schedule');
    html += thHtml('last_run', 'Last Updated');
    html += '</tr></thead><tbody>';
    groups.forEach(function(group) {
        if (group.kind !== 'plain') {
            html += '<tr class="list-group-row"><td class="list-group-cell" colspan="' + (IS_ANALYSES_PAGE ? '7' : '8') + '">'
                + catalogGroupHeaderHtml(group) + '</td></tr>';
        }
        group.items.forEach(function(r) {
        var disabled = !canOpen(r);
        var entry = r.html_entry || 'index.html';
        var href = disabled ? '' : consoleReportUrl(apiUrl('/r/' + r.slug + '/' + (r.native ? '' : entry)));
        var cls = disabled ? ' class="disabled"' : '';
        var rowTarget = disabled ? '' : ' data-console-report-url="' + escAttr(href) + '"'
            + ' data-console-report-title="' + escAttr(r.name) + '"';
        var dot = statusDot(r);
        // <wbr> lets the tags wrap one by one. Without a break between them the
        // whole group is a single unbreakable word, which keeps the Report
        // column as wide as every tag side by side.
        var tagHtml = (r.tags || []).map(function(t) {
            return '<span class="tag" data-tag="' + escAttr(t) + '" style="margin-left:4px">' + esc(t) + '</span>';
        }).join('<wbr>');
        html += '<tr' + cls + rowTarget + ' data-slug="' + r.slug + '">';
        html += '<td class="list-fav" data-label="Favorite">' + favBtnHtml(r.slug) + '</td>';
        html += '<td class="list-email" data-label="Deliveries">' + (r.native ? '' : emailBtnHtml(r.slug)) + '</td>';
        html += '<td class="list-report" data-label="' + (IS_ANALYSES_PAGE ? 'Analysis' : 'Report') + '"><div class="list-name">'
            + (disabled ? '<span class="list-title">' + esc(r.name) + '</span>'
                : '<a class="list-title" href="' + escAttr(href) + '" data-console-report-title="'
                    + escAttr(r.name) + '">' + esc(r.name) + '</a>')
            + '<span class="list-tags">' + tagHtml + '</span></div>'
            + '<div class="list-desc" title="' + escAttr(r.description || '') + '">' + esc(r.description || '') + '</div></td>';
        html += '<td data-label="Category">' + esc(r.category || '') + '</td>';
        html += '<td data-label="Studio">' + (r.studio ? '<span class="studio-badge">' + r.studio.toUpperCase() + '</span>' : '—') + '</td>';
        html += '<td data-label="Status"><span class="list-status ' + dot.cls + '"' + (dot.title ? ' title="' + escAttr(dot.title) + '"' : '') + '></span><span class="list-status-label">' + esc(dot.label) + '</span> ' + availabilityBadgesHtml(r) + '</td>';
        if (!IS_ANALYSES_PAGE) html += '<td data-label="Schedule">' + cronLabel(r.schedule)
            + (r.refresh_suspended_at ? ' ' + refreshPausedBadgeHtml(r) : '') + '</td>';
        html += '<td data-label="Last updated">' + (r.native ? 'Available ' + relativeTime(r.last_built_at) : r.last_run ? relativeTime(r.last_run) : '<span style="color:var(--text3)">Never</span>') + '</td>';
        html += '</tr>';
        });
    });
    html += '</tbody></table></div>';
    return html;
}

/* Cards and rows use the same catalog sections. Favorites and recents stay
   visible above the category catalog on All; focused tabs and search results
   remain one sortable set. */
function catalogGroups(sortedPool, isSearching) {
    if (isSearching || activeFolder !== 'all') {
        return [{ kind: 'plain', items: sortedPool }];
    }

    var groups = [];
    var favorites = sortedPool.filter(function(r) { return isFav(r.slug); });
    if (favorites.length) {
        groups.push({ kind: 'favorites', label: 'Favorites', icon: STAR_FILLED, items: favorites });
    }

    var recent = getRecent().map(function(slug) {
        return sortedPool.find(function(r) { return r.slug === slug; });
    }).filter(Boolean).slice(0, 4);
    if (recent.length) {
        groups.push({ kind: 'recent', label: 'Recently Viewed', icon: CLOCK_SVG, items: recent });
    }

    var categories = Object.create(null);
    sortedPool.forEach(function(r) {
        var category = r.category || 'Uncategorized';
        if (!categories[category]) categories[category] = [];
        categories[category].push(r);
    });
    Object.keys(categories).forEach(function(category) {
        groups.push({ kind: 'category', label: category, items: categories[category] });
    });
    return groups;
}

function catalogGroupHeaderHtml(group) {
    if (group.kind === 'plain') return '';
    if (group.kind === 'category') {
        return '<div class="category-label">' + esc(group.label) + '</div>';
    }
    return '<div class="section-header">' + group.icon
        + '<span class="section-title">' + group.label + '</span></div>';
}

/* ── Folder tabs ── */
/* Categories are user-defined and unbounded — studios in production run 20+.
   They used to render as one long row inside a container whose scrollbar
   portal.css deliberately hides, so most categories were both off-screen and
   undiscoverable, and nothing ever scrolled the active one into view: the
   dashboard could sit filtered by a category the user could not see (and
   activeFolder persists, so that survived reloads).

   Now: tabs that do not fit move into a filterable "More" menu, and the
   active category is always promoted into the visible row. */
function catTabHtml(cat, count) {
    return '<button class="folder-tab' + (activeFolder === cat ? ' active' : '')
        + '" data-cat data-folder="' + escAttr(cat) + '">'
        + esc(cat) + ' <span class="count">' + count + '</span></button>';
}

function categorySelectHtml(cats, favCount, recentCount) {
    var options = [['all', 'All', dashboardReports().length]];
    if (favCount > 0) options.push(['_favorites', 'Favorites', favCount]);
    if (recentCount > 0) options.push(['_recent', 'Recent', recentCount]);
    cats.forEach(function(cat) { options.push([cat[0], cat[0], cat[1]]); });
    return '<label class="category-select"><span>Category</span><select data-choice-picker data-picker-label="' + (IS_ANALYSES_PAGE ? 'Analysis' : 'Report') + ' category" data-picker-search-placeholder="Search categories" data-picker-empty-state="No categories match." aria-label="' + (IS_ANALYSES_PAGE ? 'Analysis' : 'Report') + ' category">'
        + options.map(function(option) {
            return '<option value="' + escAttr(option[0]) + '"'
                + (activeFolder === option[0] ? ' selected' : '') + '>'
                + esc(option[1]) + ' (' + option[2] + ')</option>';
        }).join('') + '</select></label>';
}

function renderTabs(preservePickerState) {
    const cats = Array.from(getCategories());
    const tabsEl = document.getElementById('folderTabs');
    const favCount = dashboardReports().filter(function(r) { return isFav(r.slug); }).length;
    const recentSlugs = getRecent();
    const recentCount = recentSlugs.filter(function(s) { return dashboardReports().some(function(r) { return r.slug === s; }); }).length;

    if (window.matchMedia('(max-width: 767px)').matches) {
        const currentSelect = tabsEl.querySelector('.category-select select');
        const currentPicker = currentSelect && currentSelect._trellumChoice;
        const pickerState = preservePickerState !== false && currentPicker ? {
            query: currentPicker.search.value,
            open: !currentPicker.popup.hidden,
            focusSearch: document.activeElement === currentPicker.search,
            focusTrigger: document.activeElement === currentPicker.trigger
        } : null;
        tabsEl.innerHTML = categorySelectHtml(cats, favCount, recentCount);
        if (window.TrellumChoices) {
            window.TrellumChoices.init(tabsEl);
            const nextSelect = tabsEl.querySelector('.category-select select');
            const nextPicker = nextSelect && nextSelect._trellumChoice;
            if (pickerState && nextPicker) {
                if (pickerState.open) nextPicker.open();
                nextPicker.search.value = pickerState.query;
                nextPicker.refresh();
                if (pickerState.focusSearch) nextPicker.search.focus({ preventScroll: true });
                else if (pickerState.focusTrigger) nextPicker.trigger.focus({ preventScroll: true });
            }
        }
        return;
    }

    /* Carried across re-renders: render() runs on every search keystroke. */
    const prev = tabsEl.querySelector('.folder-more');
    const wasOpen = prev ? prev.open : false;
    const prevFilter = prev && prev.querySelector('.folder-more-filter');
    const filterText = prevFilter ? prevFilter.value : '';
    const activeElement = document.activeElement;
    const hadMenuFocus = prev && prev.contains(activeElement);
    const focusedFolder = hadMenuFocus ? activeElement.dataset.folder : null;

    /* Pinned tabs never move into the menu — they are the high-traffic ones. */
    let pinned = '<button class="folder-tab' + (activeFolder === 'all' ? ' active' : '') + '" data-folder="all">'
        + FOLDER_SVG + 'All <span class="count">' + dashboardReports().length + '</span></button>';
    if (favCount > 0) {
        pinned += '<button class="folder-tab' + (activeFolder === '_favorites' ? ' active' : '') + '" data-folder="_favorites">'
            + STAR_FILLED + 'Favorites <span class="count">' + favCount + '</span></button>';
    }
    if (recentCount > 0) {
        pinned += '<button class="folder-tab' + (activeFolder === '_recent' ? ' active' : '') + '" data-folder="_recent">'
            + CLOCK_SVG + 'Recent <span class="count">' + recentCount + '</span></button>';
    }

    /* Pass 1: lay every tab out so the browser can measure it. No paint
       happens between the two writes — this is all one synchronous frame. */
    tabsEl.innerHTML = pinned
        + cats.map(function(e) { return catTabHtml(e[0], e[1]); }).join('')
        /* The count is rendered at its widest possible value so the reserved
           width is never an underestimate — measuring "0" here left the row a
           few pixels over once the real count went double-digit. */
        + '<details class="folder-more"><summary class="folder-tab folder-more-summary">'
        + 'More <span class="count">' + cats.length + '</span></summary></details>';

    const split = splitTabs(tabsEl, cats);

    /* Pass 2: the row as it will actually be used. */
    let html = pinned;
    split.visible.forEach(function(i) { html += catTabHtml(cats[i][0], cats[i][1]); });
    if (split.overflow.length) {
        html += '<details class="folder-more catalog-popover"' + (wasOpen ? ' open' : '') + '>'
            + '<summary class="folder-tab folder-more-summary" data-catalog-popover-trigger id="folderMoreTrigger"'
            + ' aria-label="More categories" aria-controls="folderMoreMenu" aria-expanded="' + wasOpen + '">'
            + 'More <span class="count">' + split.overflow.length + '</span></summary>'
            + '<div class="folder-more-menu" id="folderMoreMenu" role="group" aria-labelledby="folderMoreTrigger">'
            + '<input type="text" class="folder-more-filter" placeholder="Search categories…"'
            + ' aria-label="Search categories" value="' + escAttr(filterText) + '">'
            + '<div class="folder-more-list">'
            + split.overflow.map(function(i) {
                return '<button type="button" class="folder-menu-item" data-folder="' + escAttr(cats[i][0]) + '">'
                    + '<span class="folder-menu-label">' + esc(cats[i][0]) + '</span>'
                    + '<span class="count">' + cats[i][1] + '</span></button>';
            }).join('')
            + '</div><p class="folder-more-empty" hidden>No category matches.</p>'
            + '</div></details>';
    }
    tabsEl.innerHTML = html;
    if (filterText) filterMoreMenu(tabsEl, filterText);
    if (wasOpen && split.overflow.length) placeCatalogMenu(tabsEl.querySelector('.folder-more'));
    if (hadMenuFocus) {
        const preferred = focusedFolder
            ? tabsEl.querySelector('[data-folder="' + CSS.escape(focusedFolder) + '"]:not([hidden])')
            : tabsEl.querySelector(activeElement === prevFilter ? '.folder-more-filter' : '.folder-more-summary');
        const target = preferred || tabsEl.querySelector('.folder-more-summary, .folder-tab.active');
        if (target) target.focus({ preventScroll: true });
    }
}

/* Which category tabs fit on one row, given the pinned tabs and (when it is
   needed) the More control. Returns indices into `cats`. */
function splitTabs(tabsEl, cats) {
    const catTabs = Array.from(tabsEl.querySelectorAll('.folder-tab[data-cat]'));
    const avail = tabsEl.clientWidth;
    const all = cats.map(function(_, i) { return i; });
    if (!avail || !catTabs.length) return { visible: all, overflow: [] };

    /* The row is a flex container with a gap, which offsetWidth does not
       include — leaving it out silently overfills the row by gap x tabs. */
    const gap = parseFloat(getComputedStyle(tabsEl).columnGap) || 0;

    let base = 0;
    tabsEl.querySelectorAll('.folder-tab:not([data-cat]):not(.folder-more-summary)')
        .forEach(function(t) { base += t.offsetWidth + gap; });

    const widths = catTabs.map(function(t) { return t.offsetWidth + gap; });
    const total = widths.reduce(function(a, b) { return a + b; }, 0);
    if (base + total <= avail) return { visible: all, overflow: [] };

    const moreWidth = tabsEl.querySelector('.folder-more').offsetWidth + gap;
    let used = base + moreWidth;
    let cut = 0;
    /* Once one tab overflows every later one does too, so the row keeps the
       registry's category order instead of shuffling narrow tabs forward. */
    while (cut < widths.length && used + widths[cut] <= avail) {
        used += widths[cut];
        cut++;
    }

    const visible = all.slice(0, cut);
    const overflow = all.slice(cut);

    /* The active category must always be on screen. If it overflowed, drop
       visible tabs from the end until it fits, then show it last. */
    const activeIdx = cats.findIndex(function(e) { return e[0] === activeFolder; });
    if (activeIdx >= cut) {
        while (visible.length && used + widths[activeIdx] > avail) {
            used -= widths[visible.pop()];
        }
        overflow.splice(overflow.indexOf(activeIdx), 1);
        visible.push(activeIdx);
        overflow.sort(function(a, b) { return a - b; });
    }
    return { visible: visible, overflow: overflow };
}

function filterMoreMenu(tabsEl, query) {
    const q = query.trim().toLowerCase();
    let shown = 0;
    tabsEl.querySelectorAll('.folder-menu-item').forEach(function(item) {
        const label = item.querySelector('.folder-menu-label').textContent.toLowerCase();
        const hit = !q || label.indexOf(q) !== -1;
        item.hidden = !hit;
        if (hit) shown++;
    });
    const empty = tabsEl.querySelector('.folder-more-empty');
    if (empty) empty.hidden = shown > 0;
}

/* ── Empty states ── */
function emptyStateHtml(isSearching) {
    var contentLabel = IS_ANALYSES_PAGE ? 'analyses' : 'reports';
    if (activeFolder === '_favorites' && _favoritesFailed) {
        return '<div class="empty-state">' + SEARCH_SVG + '<p>Favorites could not be loaded.</p>'
            + '<button type="button" class="ops-action-btn" data-favorites-retry>Try again</button></div>';
    }
    if (activeFolder === '_favorites' && !_favoritesReady) {
        return '<div class="empty-state">' + SEARCH_SVG + '<p>Loading favorites…</p></div>';
    }
    if (IS_ANALYSES_PAGE && !isSearching && dashboardReports().length === 0) {
        var cta = (P && P.user && (P.user.role === 'developer' || P.user.role === 'admin'))
            ? '<p style="margin-top:12px"><a class="ui-btn primary" data-console-nav href="'
                + escAttr(P.prefix + '/chat?intent=analysis') + '">Create analysis</a></p>'
            : '';
        return '<div class="empty-state">' + SEARCH_SVG
            + '<p>No analyses yet. Create an analysis in AI workspace or publish one from your analytics repository to share a finding here.</p>'
            + cta + '</div>';
    }
    /* First run: the studio has no reports at all. Point an admin at the one
       action that fixes it — connecting the studio's reports repository. */
    if (reports.length === 0) {
        var html = '<div class="empty-state">' + SEARCH_SVG;
        if (P && P.user && P.user.role === 'admin') {
            html += '<p>No reports yet — connect this studio’s git repository and reports appear here.</p>'
                + '<p style="margin-top:12px"><a class="ops-action-btn" data-console-nav href="'
                + escAttr(apiUrl('/settings/repo')) + '">Configure repository</a></p>';
        } else {
            html += '<p>No reports yet — ask a studio admin to connect the reports repository.</p>';
        }
        return html + '</div>';
    }
    if (isSearching) {
        return '<div class="empty-state">' + SEARCH_SVG
            + '<p>No ' + contentLabel + ' match \u201c' + esc(searchQuery) + '\u201d.</p>'
            + '<p class="muted" style="font-size:13px;margin:0">Search looks at the name, description, tags and category.</p>'
            + '<button type="button" class="ui-btn ghost" data-clear-search>Clear search</button></div>';
    }
    return '<div class="empty-state">' + SEARCH_SVG
        + '<p>No ' + contentLabel + ' in this category</p>'
        + '</div>';
}

/* "3 of 9" beside the catalog field while a query is active. */
function updateSearchCount(matches, total) {
    var el = document.getElementById('catalogSearchCount');
    if (!el) return;
    el.hidden = !searchQuery;
    el.textContent = searchQuery ? matches + ' of ' + total : '';
}

function signalCatalogReady(container) {
    // Favorites are primary content when this is the selected list. History
    // restoration must wait for its rows, rather than the short loading message.
    if (activeFolder === '_favorites' && !_favoritesReady && !_favoritesFailed) return;
    container.dataset.catalogReady = 'true';
    window.dispatchEvent(new Event('trellum:catalog-ready'));
}

/* ── Main render ── */
function render(preservePickerState) {
    if (_catalogNavigationPending) return;
    const container = document.getElementById('content');
    if (_catalogSelectionState) {
        // Keep the outgoing rows until the selected primary content is ready.
        return;
    }
    const q = searchQuery.toLowerCase();
    const isSearching = q.length > 0;

    /* Validate persisted tab still exists */
    if (activeFolder !== 'all' && activeFolder !== '_favorites' && activeFolder !== '_recent') {
        var cats = getCategories();
        if (!cats.has(activeFolder)) activeFolder = 'all';
    }

    /* Build pool: tab + search filter */
    let pool;
    var shown = dashboardReports();
    if (isSearching) {
        pool = shown.filter(function(r) { return matchesSearch(r, q); });
    } else if (activeFolder === '_favorites') {
        pool = shown.filter(function(r) { return isFav(r.slug); });
    } else if (activeFolder === '_recent') {
        var recentOrder = getRecent();
        pool = recentOrder.map(function(s) { return shown.find(function(r) { return r.slug === s; }); }).filter(Boolean);
    } else if (activeFolder !== 'all') {
        pool = shown.filter(function(r) { return (r.category || 'Uncategorized') === activeFolder; });
    } else {
        pool = shown.slice();
    }

    /* Operations view: show folders for category filtering, hide studios */
    if (viewMode === 'ops') {
        document.getElementById('catalogToolbar').innerHTML = '';
        renderTabs(preservePickerState);
        document.getElementById('studioBar').style.display = 'none';
        document.getElementById('folderTabs').parentElement.style.display = '';
        renderOperations();
        _restoreDsState();
        syncToUrl();
        return;
    }

    /* Show studio bar for card/list views */
    {
        renderStudioPills();
        if (_allStudios.length > 1) {
            pool = pool.filter(function(r) { return !r.studio || activeStudios.has(r.studio); });
        }
    }

    /* Controls share the category rail. Populate them first so renderTabs()
       measures the space that is actually left for category buttons. */
    document.getElementById('catalogToolbar').innerHTML = renderSummary();
    renderTabs(preservePickerState);

    updateSearchCount(pool.length, _catalogPartial() ? _catalogTotal : shown.length);
    let html = isSearching && pool.length ? renderSearchFeedback(pool.length, q) : '';

    if (!pool.length) {
        html += emptyStateHtml(isSearching) + catalogMoreHtml(isSearching);
        container.innerHTML = html;
        signalCatalogReady(container);
        syncToUrl();
        return;
    }

    if (viewMode === 'list') {
        html += listTableHtml(catalogGroups(sortReports(pool), isSearching)) + catalogMoreHtml(isSearching);
        container.innerHTML = html;
        signalCatalogReady(container);
        syncToUrl();
        return;
    }

    /* Card view: apply card sort */
    var sortedPool = sortCardsPool(pool);

    catalogGroups(sortedPool, isSearching).forEach(function(group) {
        html += catalogGroupHeaderHtml(group) + '<div class="card-grid">';
        group.items.forEach(function(r) { html += cardHtml(r); });
        html += '</div>';
    });
    html += catalogMoreHtml(isSearching);

    container.innerHTML = html;
    signalCatalogReady(container);

    /* Bind card sort dropdown. The control is replaced whenever render()
       rebuilds the catalog toolbar, so this listener stays single-use. */
    var csel = document.getElementById('cardSortSelect');
    if (csel) {
        csel.addEventListener('change', function() {
            cardSortCol = csel.value;
            localStorage.setItem('trellum_portal_card_sort', cardSortCol);
            render();
        });
    }

    syncToUrl();
}

function clearSearch() {
    document.getElementById('searchInput').value = '';
    searchQuery = '';
    clearTimeout(_opsSearchTimer);
    clearTimeout(_localSearchTimer);
    render();
}
document.addEventListener('click', function(e) {
    if (!e.target.closest || !e.target.closest('[data-clear-search]')) return;
    clearSearch();
    document.getElementById('searchInput').focus();
});

/* ── Event delegation ── */
document.getElementById('searchInput').addEventListener('input', function(e) {
    searchQuery = e.target.value;
    if (searchQuery) activeFolder = 'all';
    if (IS_OPS_PAGE) {
        /* Operations re-reads on every render: wait for a typing pause. */
        clearTimeout(_opsSearchTimer);
        _opsSearchTimer = setTimeout(render, 400);
        return;
    }
    clearTimeout(_localSearchTimer);
    _localSearchTimer = setTimeout(render, 150);
    if (_catalogPartial()) {
        clearTimeout(_catalogSearchTimer);
        _catalogSearchTimer = setTimeout(function() { _catalogServerSearch(searchQuery); }, 400);
    }
});

document.getElementById('folderTabs').addEventListener('click', function(e) {
    const tab = e.target.closest('[data-folder]');
    if (!tab) return;
    activeFolder = tab.dataset.folder;
    localStorage.setItem('trellum_portal_tab', activeFolder);
    /* Picking from the menu closes it; renderTabs then promotes the chosen
       category into the visible row. */
    const menu = tab.closest('.folder-more');
    if (menu) setCatalogPopoverOpen(menu, false);
    render();
    if (menu) {
        const activeTab = this.querySelector('.folder-tab.active');
        if (activeTab) activeTab.focus({ preventScroll: true });
    }
});

document.getElementById('folderTabs').addEventListener('change', function(e) {
    if (!e.target.closest('.category-select')) return;
    activeFolder = e.target.value;
    localStorage.setItem('trellum_portal_tab', activeFolder);
    render(false);
});

/* Filtering the More menu must not re-render the row — that would blow away
   the input the user is typing in. */
document.getElementById('folderTabs').addEventListener('input', function(e) {
    if (!e.target.classList.contains('folder-more-filter')) return;
    filterMoreMenu(this, e.target.value);
});

document.addEventListener('click', function(e) {
    if (e.target.closest && e.target.closest('[data-favorites-retry]')) {
        _favoritesFailed = false;
        _favoritesReady = false;
        render();
        loadFavorites().then(function() { if (activeFolder === '_favorites') render(); });
        return;
    }
});

/* The row is measured, so a resize can change what fits. */
var _tabFitTimer = null;
function scheduleTabFit() {
    clearTimeout(_tabFitTimer);
    _tabFitTimer = setTimeout(renderTabs, 120);
}
window.addEventListener('resize', scheduleTabFit);
/* The admin grid also changes tracks when the sidebar animates, without a
   window resize. Refit after its width settles; ignore height-only changes
   from rendering the tabs themselves. */
const discoveryTabs = document.querySelector('#showUnavailable') && document.getElementById('folderTabs');
if (discoveryTabs) {
    let tabWidth = discoveryTabs.clientWidth;
    new ResizeObserver(function() {
        const width = discoveryTabs.clientWidth;
        if (width === tabWidth) return;
        tabWidth = width;
        scheduleTabFit();
    }).observe(discoveryTabs);
}

/* Studio filter pills */
document.getElementById('studioFilters').addEventListener('click', function(e) {
    var pill = e.target.closest('[data-studio]');
    if (!pill) return;
    var val = pill.dataset.studio;
    if (val === '__all__') {
        activeStudios = new Set(_allStudios);
    } else {
        if (activeStudios.has(val)) {
            activeStudios.delete(val);
            if (activeStudios.size === 0) activeStudios = new Set(_allStudios);
        } else {
            activeStudios.add(val);
        }
    }
    localStorage.setItem('trellum_portal_studios', JSON.stringify(Array.from(activeStudios)));
    render();
});

document.getElementById('content').addEventListener('click', function(e) {
    /* Clickable tags */
    var tagEl = e.target.closest('[data-tag]');
    if (tagEl) {
        e.preventDefault();
        e.stopPropagation();
        searchQuery = tagEl.dataset.tag;
        document.getElementById('searchInput').value = searchQuery;
        activeFolder = 'all';
        localStorage.setItem('trellum_portal_tab', 'all');
        render();
        return;
    }

    const runBtn = e.target.closest('[data-run]');
    if (runBtn) {
        e.preventDefault();
        e.stopPropagation();
        runReport(runBtn.dataset.run);
        return;
    }
    const favBtn = e.target.closest('[data-fav]');
    if (favBtn) {
        e.preventDefault();
        e.stopPropagation();
        toggleFav(favBtn.dataset.fav);
        return;
    }
    const emailBtn = e.target.closest('[data-email]');
    if (emailBtn) {
        e.preventDefault();
        e.stopPropagation();
        var slug = emailBtn.dataset.email;
        var rep = reports.find(function(r) { return r.slug === slug; });
        window.ReportDelivery.open(P.prefix, slug, rep ? rep.name : slug, emailBtn);
        return;
    }
    const th = e.target.closest('[data-sort]');
    if (th) {
        const col = th.dataset.sort;
        if (sortCol === col) { sortAsc = !sortAsc; }
        else { sortCol = col; sortAsc = col === 'last_run' ? false : true; }
        localStorage.setItem('trellum_portal_sort_col', sortCol);
        localStorage.setItem('trellum_portal_sort_asc', String(sortAsc));
        render();
        return;
    }

    /* Track recent on card click */
    var card = e.target.closest('a.card[data-slug]');
    if (card) {
        if (card.classList.contains('disabled')) { e.preventDefault(); return; }
        trackRecent(card.dataset.slug);
        return;
    }
    var reportRow = e.target.closest('tr[data-console-report-url]');
    if (reportRow && !e.target.closest('button,a,[data-tag]')) {
        trackRecent(reportRow.dataset.slug);
        openConsoleReport(reportRow.dataset.consoleReportUrl, e, reportRow.dataset.consoleReportTitle);
    }
});

function openConsoleReport(href, event, title) {
    if (event && (event.button !== 0 || event.metaKey || event.ctrlKey
            || event.shiftKey || event.altKey)) return true;
    if (event) event.preventDefault();
    if (window.TrellumConsoleReportHost
            && window.TrellumConsoleReportHost.open(href, { title: title })) return false;
    window.location.assign(href);
    return false;
}

/* ── Toasts ──
   Stacked: each toast is appended to a live region and dismisses on its
   own timer, so a burst of results is readable instead of overwriting
   itself. Oldest is dropped once the stack is full. */
const TOAST_MAX = 4;

function _toastStack() {
    var stack = document.getElementById('toastStack');
    if (!stack) {
        stack = document.createElement('div');
        stack.id = 'toastStack';
        stack.className = 'toast-stack';
        stack.setAttribute('aria-live', 'polite');
        stack.setAttribute('aria-atomic', 'false');
        document.body.appendChild(stack);
    }
    return stack;
}

function showToast(msg, type, ms) {
    var stack = _toastStack();
    while (stack.children.length >= TOAST_MAX) stack.removeChild(stack.firstChild);
    var div = document.createElement('div');
    div.className = 'toast ' + (type || 'info');
    div.setAttribute('role', type === 'error' ? 'alert' : 'status');
    if (type === 'error') {
        var truncated = msg.length > 120 ? msg.substring(0, 120) + '...' : msg;
        div.innerHTML = '<span>' + esc(truncated) + '</span><span class="toast-details">View details</span>';
        div.addEventListener('click', function() { div.remove(); toggleErrorLog(); });
        setTimeout(function() { div.remove(); }, 6000);
    } else {
        div.textContent = msg;
        setTimeout(function() { div.remove(); }, ms || 4000);
    }
    stack.appendChild(div);
}

/* ── Run report ── */
function invalidate_registry_cache() {
    return studioFetch('/api/system/registry/refresh', { method: 'POST' }).catch(function() {});
}

function runReport(slug, cacheMode) {
    if (_runningSet[slug]) return;
    _runningSet[slug] = true;
    render();
    var body = {};
    /* `cache_mode` is what the Django run endpoint reads; `cache` is kept for
       the legacy handler's key so either backend accepts the request. */
    if (cacheMode && cacheMode !== 'normal') { body.cache = cacheMode; body.cache_mode = cacheMode; }
    studioFetch('/api/reports/' + encodeURIComponent(slug) + '/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
    })
        .then(function(resp) { return resp.json(); })
        .then(function(data) {
            if (data.status === 'already_running') {
                delete _runningSet[slug];
                showToast(slug + ' is already running', 'error');
                render();
                return;
            }
            pollReportRun(slug, cacheMode);
        })
        .catch(function(err) {
            delete _runningSet[slug];
            var r = reports.find(function(x) { return x.slug === slug; });
            var errMsg = 'Failed to start ' + slug + ': ' + err.message;
            if (r) addError(slug, r.name, errMsg);
            showToast(errMsg, 'error');
            render();
        });
}

function pollReportRun(slug, cacheMode) {
    function schedule() { setTimeout(poll, 2000); }
    function poll() {
        if (!_runningSet[slug]) return;
        boundedFetch(apiUrl('/api/reports/' + encodeURIComponent(slug) + '/status'))
            .then(function(resp) { return resp.json(); })
            .then(function(st) {
                if (st.state === 'running' || st.state === 'queued') { schedule(); return; }
                delete _runningSet[slug];
                return studioFetch('/api/registry')
                    .then(function(resp) { return resp.json(); })
                    .then(function(reg) {
                        reports = reg.reports;
                        var r = reports.find(function(x) { return x.slug === slug; });
                        var hist = st.history && st.history[0];
                        if (hist && hist.status === 'success') {
                            if (r) { r.last_error = null; r.has_output = true; }
                            var modeLabel = cacheMode === 'fresh' ? ' (fresh)' : cacheMode === 'force' ? ' (cached)' : '';
                            showToast(r ? r.name + ' updated' + modeLabel : slug + ' done', 'success');
                        } else if (hist && hist.status === 'error') {
                            var errMsg = (r && r.last_error) || 'run failed';
                            if (r) r.last_error = errMsg;
                            addError(slug, r ? r.name : slug, errMsg);
                            showToast(errMsg, 'error');
                        } else {
                            showToast(slug + ' finished', 'success');
                        }
                        render();
                    });
            })
            .catch(function() {
                delete _runningSet[slug];
                render();
            });
    }
    setTimeout(poll, 0);
}

/* ── Error log panel ── */
function addError(slug, name, message) {
    _errorLog.unshift({
        timestamp: new Date().toISOString(),
        slug: slug,
        name: name || slug,
        message: message
    });
    updateErrorBadge();
}

function updateErrorBadge() {
    var badge = document.getElementById('errorLogBadge');
    var btn = document.getElementById('errorLogBtn');
    // The button now lives in the summary bar (renderSummary), which the
    // Operations view never renders -- an action there can still addError()
    // (the toast already told the user), so this has nothing to update.
    if (!badge || !btn) return;
    if (_errorLog.length > 0) {
        badge.textContent = _errorLog.length;
        badge.style.display = 'flex';
        btn.classList.add('has-errors');
    } else {
        badge.style.display = 'none';
        btn.classList.remove('has-errors');
    }
    var countEl = document.getElementById('errorLogCount');
    if (countEl) countEl.textContent = _errorLog.length > 0 ? '(' + _errorLog.length + ')' : '';
}

var _drawerReturnFocus = {};
function drawerFocusables(drawer) {
    return Array.prototype.filter.call(drawer.querySelectorAll(
        'a[href], button:not([disabled]), summary, input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    ), function(el) { return el.getClientRects().length > 0; });
}

function setDrawerOpen(drawerId, overlayId, open, trigger) {
    var drawer = document.getElementById(drawerId);
    var overlay = document.getElementById(overlayId);
    if (!drawer || !overlay || drawer.classList.contains('open') === open) return;
    if (open) {
        _drawerReturnFocus[drawerId] = trigger || document.activeElement;
        drawer.removeAttribute('inert');
        drawer.setAttribute('aria-hidden', 'false');
        drawer.classList.add('open');
        overlay.classList.add('open');
        /* Commit the first slide frame before focusing a drawer control. */
        requestAnimationFrame(function() {
            requestAnimationFrame(function() {
                if (!drawer.classList.contains('open')) return;
                var first = drawerFocusables(drawer)[0];
                if (first) first.focus({ preventScroll: true });
            });
        });
    } else {
        var returnFocus = _drawerReturnFocus[drawerId];
        if (returnFocus && returnFocus.isConnected) returnFocus.focus({ preventScroll: true });
        drawer.classList.remove('open');
        overlay.classList.remove('open');
        drawer.setAttribute('inert', '');
        drawer.setAttribute('aria-hidden', 'true');
        delete _drawerReturnFocus[drawerId];
    }
}

function toggleErrorLog(trigger) {
    var drawer = document.getElementById('errorLogDrawer');
    var isOpen = drawer.classList.contains('open');
    if (isOpen) {
        setDrawerOpen('errorLogDrawer', 'errorLogOverlay', false);
    } else {
        renderErrorLog();
        setDrawerOpen('errorLogDrawer', 'errorLogOverlay', true, trigger);
    }
}

function renderErrorLog() {
    var body = document.getElementById('errorLogBody');
    updateErrorBadge();
    if (_errorLog.length === 0) {
        body.innerHTML = '<div class="error-log-empty">No errors recorded this session.</div>';
        return;
    }
    var html = '';
    _errorLog.forEach(function(entry, idx) {
        html += '<div class="error-log-entry">'
            + '<div class="error-log-entry-header">'
            + '<span class="error-log-entry-name">' + esc(entry.name) + '</span>'
            + '<span style="display:flex;align-items:center;gap:8px;">'
            + '<span class="error-log-entry-time">' + relativeTime(entry.timestamp) + '</span>'
            + '<button class="error-log-entry-dismiss" type="button" data-dismiss-error="' + idx + '" title="Dismiss">&times;</button>'
            + '</span>'
            + '</div>'
            + '<div class="error-log-entry-msg">' + esc(entry.message) + '</div>'
            + '</div>';
    });
    body.innerHTML = html;
}

function dismissError(idx) {
    _errorLog.splice(idx, 1);
    updateErrorBadge();
    renderErrorLog();
}

function clearErrorLog() {
    _errorLog = [];
    updateErrorBadge();
    renderErrorLog();
}

/* ── Validation drawer ── */
function closeValidation() {
    setDrawerOpen('validationDrawer', 'validationOverlay', false);
}

/* Operations lists reports with their validation summary only; the checks and
   details of one report are read when its drawer opens, and fill in at once. */
var _validationSlug = null;
function showValidation(slug, trigger) {
    var r = reports.find(function(rep) { return rep.slug === slug; });
    if (!r) return;
    _validationSlug = slug;
    _renderValidationBody(r);
    setDrawerOpen('validationDrawer', 'validationOverlay', true, trigger);
    if (IS_OPS_PAGE && !r._validationRead) {
        r._validationRead = true;
        studioFetch('/api/reports/' + encodeURIComponent(slug) + '/validation')
            .then(function(resp) { return resp.ok ? resp.json() : null; })
            .then(function(data) {
                if (!data || data.error || !(data.summary || data.checks)) return;
                r.validation = { summary: data.summary || (r.validation && r.validation.summary) || {}, checks: data.checks || [] };
                if (data.details) r.details = data.details;
                var drawer = document.getElementById('validationDrawer');
                if (_validationSlug === slug && drawer && drawer.classList.contains('open')) _renderValidationBody(r);
            })
            .catch(function() { r._validationRead = false; });
    }
}
function _renderValidationBody(r) {
    if (!r.validation) {
        var title = document.getElementById('validationTitle');
        title.textContent = r.name + ' — Details';
        var body = document.getElementById('validationBody');
        body.innerHTML = '<div class="validation-empty">This report has not been validated yet.<br><br>'
            + '<span style="font-size:12px;color:var(--text3)">Run the report to generate validation data.</span></div>';
        return;
    }
    var v = r.validation;
    var title = document.getElementById('validationTitle');
    title.textContent = r.name + ' — Details';
    var body = document.getElementById('validationBody');

    var s = v.summary || {};
    var summaryHtml = '<div class="validation-summary">';
    if (s.pass) summaryHtml += '<span class="validation-badge pass">' + s.pass + ' pass</span>';
    if (s.fail) summaryHtml += '<span class="validation-badge fail">' + s.fail + ' fail</span>';
    if (s.warn) summaryHtml += '<span class="validation-badge warn">' + s.warn + ' warn</span>';
    if (s.info) summaryHtml += '<span class="validation-badge info">' + s.info + ' info</span>';
    if (s.suppressed) summaryHtml += '<span class="validation-badge suppressed">' + s.suppressed + ' suppressed</span>';
    summaryHtml += '</div>';

    var detailsHtml = renderDetailsBlock(r.details);

    var checks = v.checks || [];
    var groups = { fail: [], warn: [], info: [], pass: [], suppressed: [] };
    checks.forEach(function(c) {
        if (c.suppressed) {
            groups.suppressed.push(c);
            return;
        }
        if (groups[c.level]) groups[c.level].push(c);
    });

    var checksHtml = '';
    ['fail', 'warn', 'info'].forEach(function(level) {
        if (groups[level].length === 0) return;
        var labels = { fail: 'Failures', warn: 'Warnings', info: 'Info' };
        checksHtml += '<div class="validation-group">'
            + '<div class="validation-group-title">' + labels[level] + ' (' + groups[level].length + ')</div>';
        groups[level].forEach(function(c) {
            checksHtml += '<div class="validation-check ' + c.level + '">'
                + '<div class="validation-check-header">'
                + '<span class="validation-check-id">' + esc(c.id) + '</span>'
                + '<span class="validation-check-level ' + c.level + '">' + c.level + '</span>'
                + '</div>'
                + '<div class="validation-check-msg">' + esc(c.message) + '</div>'
                + (c.component || c.section ? '<div class="validation-check-meta">'
                    + (c.component ? 'Component: ' + esc(c.component) : '')
                    + (c.component && c.section ? ' &middot; ' : '')
                    + (c.section ? 'Section: ' + esc(c.section) : '')
                    + '</div>' : '')
                + '</div>';
        });
        checksHtml += '</div>';
    });

    if (groups.suppressed.length > 0) {
        checksHtml += '<div class="validation-group">'
            + '<div class="validation-group-title">Suppressed (' + groups.suppressed.length + ')</div>'
            + '<div class="validation-suppressed-note">Deliberately silenced via report.yaml. Underlying issue is real but accepted.</div>';
        groups.suppressed.forEach(function(c) {
            var dsTag = c.dataset_id ? ' &middot; <code>' + esc(c.dataset_id) + '</code>' : '';
            checksHtml += '<div class="validation-check suppressed">'
                + '<div class="validation-check-header">'
                + '<span class="validation-check-id">' + esc(c.id) + '</span>'
                + '<span class="validation-check-level suppressed">suppressed</span>'
                + '</div>'
                + '<div class="validation-check-msg">' + esc(c.message) + '</div>'
                + (c.component || c.section || c.dataset_id ? '<div class="validation-check-meta">'
                    + (c.component ? 'Component: ' + esc(c.component) : '')
                    + (c.component && c.section ? ' &middot; ' : '')
                    + (c.section ? 'Section: ' + esc(c.section) : '')
                    + dsTag
                    + '</div>' : '')
                + '</div>';
        });
        checksHtml += '</div>';
    }

    if (groups.pass.length > 0) {
        checksHtml += '<button type="button" class="validation-passed-toggle" data-validation-passed-toggle data-pass-count="' + groups.pass.length + '">Show ' + groups.pass.length + ' passed checks</button>'
            + '<div style="display:none"><div class="validation-group">'
            + '<div class="validation-group-title">Passed (' + groups.pass.length + ')</div>';
        groups.pass.forEach(function(c) {
            checksHtml += '<div class="validation-check pass">'
                + '<div class="validation-check-header">'
                + '<span class="validation-check-id">' + esc(c.id) + '</span>'
                + '<span class="validation-check-level pass">pass</span>'
                + '</div>'
                + '<div class="validation-check-msg">' + esc(c.message) + '</div>'
                + '</div>';
        });
        checksHtml += '</div></div>';
    }

    if (checks.length === 0) {
        checksHtml = '<div class="validation-empty">No validation data available.</div>';
    }

    body.innerHTML = summaryHtml + detailsHtml + checksHtml;
}

function _fmtBytes(n) {
    if (n == null || n === 0) return '0 B';
    var units = ['B', 'KB', 'MB', 'GB'];
    var i = 0; var v = n;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return v.toFixed(v < 10 && i > 0 ? 1 : 0) + ' ' + units[i];
}

function _fmtNumber(n) {
    if (n == null) return '0';
    return Number(n).toLocaleString('en-US');
}

function _statusGlyph(status, suppressed) {
    if (status === 'active') return '✓';
    if (status === 'propagated') return '↗';
    if (status === 'untracked') return '·';
    if (status === 'inactive') return suppressed ? '✗ⓢ' : '✗';
    return '';
}

function renderDetailsBlock(details) {
    if (!details) return '';

    var totals = details.totals || {};
    var mockBanner = '';
    if (details.data_source === 'mock') {
        mockBanner = '<div class="details-mock-banner">'
            + '<strong>Mock data run.</strong> Row counts and sizes are from '
            + 'synthetic test DataFrames (~30 rows each), not the real database. '
            + 'Re-run against the real DB to see production figures.</div>';
    }

    var totalsHtml = mockBanner + '<div class="details-totals">'
        + '<div class="details-totals-pill"><span class="label">Datasets</span>'
        + '<span class="value">' + _fmtNumber(totals.datasource_count || 0) + '</span></div>'
        + '<div class="details-totals-pill"><span class="label">Charts</span>'
        + '<span class="value">' + _fmtNumber(totals.chart_count || 0) + '</span></div>'
        + '<div class="details-totals-pill"><span class="label">'
        + (details.data_source === 'mock' ? 'Mock rows' : 'Total rows')
        + '</span>'
        + '<span class="value">' + _fmtNumber(totals.total_rows || 0) + '</span></div>'
        + '<div class="details-totals-pill"><span class="label">Data size</span>'
        + '<span class="value">' + _fmtBytes(totals.total_size_bytes || 0) + '</span></div>'
        + '</div>';

    var matrix = details.filter_matrix || [];

    // Group matrix rows by scope so multi-scope reports stay readable.
    var byScope = {};
    var scopeOrder = [];
    matrix.forEach(function(row) {
        var key = row.scope || '';
        if (!(key in byScope)) { byScope[key] = []; scopeOrder.push(key); }
        byScope[key].push(row);
    });

    var matrixHtml = '<div class="details-section-title">Filter coverage</div>';
    if (matrix.length === 0) {
        matrixHtml += '<div class="details-empty">No charts in this report.</div>';
    } else {
        scopeOrder.forEach(function(scope) {
            var rows = byScope[scope];
            // Collect filter columns in order of first appearance per scope.
            var cols = []; var seen = {};
            rows.forEach(function(r) {
                (r.filters || []).forEach(function(f) {
                    if (!seen[f.column]) { seen[f.column] = 1; cols.push(f.column); }
                });
            });

            if (scope) matrixHtml += '<div class="details-scope-label">Scope: ' + esc(scope) + '</div>';

            if (cols.length === 0) {
                matrixHtml += '<div class="details-empty">No FilterBar in this view — charts render statically.</div>';
                return;
            }

            matrixHtml += '<div class="details-matrix-wrap"><table class="details-matrix">';
            matrixHtml += '<thead><tr><th class="chart-col">Chart</th>';
            cols.forEach(function(c) {
                matrixHtml += '<th title="' + escAttr(c) + '">' + esc(c) + '</th>';
            });
            matrixHtml += '</tr></thead><tbody>';

            rows.forEach(function(row) {
                var byCol = {};
                (row.filters || []).forEach(function(f) { byCol[f.column] = f; });
                var title = row.chart_title || row.chart_kind || '';
                var ds = row.dataset_id ? ' [' + row.dataset_id + ']' : '';
                matrixHtml += '<tr><td class="chart-col" title="' + escAttr(title + ds) + '">'
                    + esc(title)
                    + '<span class="kind">' + esc(row.chart_kind || '') + '</span>'
                    + '</td>';
                cols.forEach(function(c) {
                    var f = byCol[c];
                    if (!f) {
                        matrixHtml += '<td class="cell"></td>';
                    } else {
                        var cls = 'cell ' + f.status + (f.suppressed ? ' suppressed' : '');
                        var sup = f.suppressed ? ' (suppressed by report.yaml)' : '';
                        matrixHtml += '<td class="' + cls + '" title="'
                            + escAttr(f.column + ' → '
                                + (f.target_column || '(none)')
                                + ' [' + f.status + sup + ']: ' + (f.reason || ''))
                            + '">' + _statusGlyph(f.status, f.suppressed) + '</td>';
                    }
                });
                matrixHtml += '</tr>';
            });
            matrixHtml += '</tbody></table></div>';
        });

        matrixHtml += '<div class="details-legend">'
            + '<span><span class="glyph active">✓</span>active</span>'
            + '<span><span class="glyph propagated">↗</span>propagated</span>'
            + '<span><span class="glyph inactive">✗</span>inactive — filter does not reach this chart</span>'
            + '<span><span class="glyph inactive">✗ⓢ</span>inactive but suppressed in report.yaml (deliberately accepted)</span>'
            + '<span><span class="glyph untracked">·</span>untracked (RawHTML / ABCompare)</span>'
            + '</div>';
    }

    return totalsHtml + matrixHtml;
}

/* ── View toggle (Cards/List) ──
   Lives in the summary bar (renderSummary), rebuilt on every render(), so
   it is wired by delegation rather than by id. Operations is a page now
   (the studio tab bar) — 'ops' is never a value this control can set. */
function setView(mode) {
    viewMode = mode === 'list' ? 'list' : 'cards';
    localStorage.setItem('trellum_portal_view', viewMode);
    render();
}
document.addEventListener('click', function(e) {
    var btn = e.target && e.target.closest ? e.target.closest('[data-setview]') : null;
    if (btn) setView(btn.getAttribute('data-setview'));
});
document.addEventListener('change', function(e) {
    if (e.target.id !== 'listSortSelect') return;
    sortCol = e.target.value;
    localStorage.setItem('trellum_portal_sort_col', sortCol);
    render();
});
document.addEventListener('click', function(e) {
    if (!e.target.closest('#listSortDirection')) return;
    sortAsc = !sortAsc;
    localStorage.setItem('trellum_portal_sort_asc', String(sortAsc));
    render();
});

/* Catalog disclosures share a single open panel and the same focus behavior. */
function getOpenCatalogPopover() {
    return document.querySelector('.catalog-popover[open], .catalog-popover.open');
}
function placeCatalogMenu(popover) {
    var trigger = popover.firstElementChild, menu = trigger.nextElementSibling;
    window.TrellumConsoleShell.placeActionMenu(trigger, menu, function () {
        setCatalogPopoverOpen(popover, false, menu.contains(document.activeElement));
    }, trigger.hasAttribute('data-ops-sys-menu-toggle'));
}
function setCatalogPopoverOpen(popover, open, restoreFocus) {
    var trigger = popover.firstElementChild;
    if (popover.tagName === 'DETAILS') popover.open = open;
    else popover.classList.toggle('open', open);
    trigger.setAttribute('aria-expanded', String(open));
    if (open) placeCatalogMenu(popover);
    else window.TrellumConsoleShell.releaseActionMenu(trigger.nextElementSibling);
    var target = open ? trigger.nextElementSibling.querySelector('input, button, a[href]')
        : restoreFocus ? trigger : null;
    if (target) target.focus({ preventScroll: true });
}
document.addEventListener('click', function(e) {
    var target = e.target;
    if (!target.closest) return;
    var trigger = target.closest('[data-catalog-popover-trigger]');
    var openPopover = getOpenCatalogPopover();
    if (trigger) {
        e.preventDefault();
        var popover = trigger.parentElement;
        if (openPopover && openPopover !== popover) setCatalogPopoverOpen(openPopover, false);
        setCatalogPopoverOpen(popover, openPopover !== popover, true);
    } else if (openPopover && !openPopover.contains(target)) {
        var active = document.activeElement;
        setCatalogPopoverOpen(openPopover, false, active === document.body || openPopover.contains(active));
    } else if (openPopover && openPopover.closest('.ops-actions, .ops-row-actions') && target.closest('a, button')) {
        setCatalogPopoverOpen(openPopover, false, true);
    }
}, true);

/* ── Keyboard shortcuts ── */
document.addEventListener('keydown', function(e) {
    if (e.defaultPrevented) return;
    var activeDrawer = document.querySelector('.error-log-drawer.open, .validation-drawer.open, .server-log-drawer.open');
    if (activeDrawer && e.key === 'Tab') {
        var items = drawerFocusables(activeDrawer);
        if (!items.length) { e.preventDefault(); return; }
        var first = items[0], last = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        return;
    }
    if (activeDrawer && e.key !== 'Escape') return;
    /* Ctrl/Cmd+K is bound once, in console-shell.js. */
    if (e.key === 'Escape') {
        if (document.querySelector('dialog[open]')) return;
        /* Close open modal drawers before background dropdowns/menus. */
        var sDrawer = document.getElementById('serverLogDrawer');
        if (sDrawer && sDrawer.classList.contains('open')) {
            e.preventDefault();
            closeServerLog();
            return;
        }
        var vDrawer = document.getElementById('validationDrawer');
        if (vDrawer && vDrawer.classList.contains('open')) {
            e.preventDefault();
            closeValidation();
            return;
        }
        var drawer = document.getElementById('errorLogDrawer');
        if (drawer && drawer.classList.contains('open')) {
            e.preventDefault();
            toggleErrorLog();
            return;
        }
        var popover = getOpenCatalogPopover();
        if (popover) {
            e.preventDefault();
            setCatalogPopoverOpen(popover, false, true);
        }
    }
});

/* CSP-safe delegated UI handlers (no inline onclick/onchange attributes). */
document.addEventListener('click', function(e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var disabledCard = t.closest('a.card.disabled');
    if (disabledCard) { e.preventDefault(); return; }
    var errBtn = t.closest('[data-error-log-toggle]');
    if (errBtn) { toggleErrorLog(errBtn); return; }
    var errClear = t.closest('[data-error-clear]');
    if (errClear) { clearErrorLog(); return; }
    var dismissBtn = t.closest('[data-dismiss-error]');
    if (dismissBtn) { e.stopPropagation(); dismissError(Number(dismissBtn.dataset.dismissError)); return; }
    var drawerClose = t.closest('[data-drawer-close]');
    if (drawerClose) {
        var kind = drawerClose.dataset.drawerClose;
        if (kind === 'errorLog') toggleErrorLog();
        else if (kind === 'validation') closeValidation();
        else if (kind === 'serverLog') closeServerLog();
        return;
    }
    var passToggle = t.closest('[data-validation-passed-toggle]');
    if (passToggle) {
        var box = passToggle.nextElementSibling;
        if (box) {
            var hidden = box.style.display === 'none';
            box.style.display = hidden ? 'block' : 'none';
            passToggle.textContent = hidden ? 'Hide passed checks' : 'Show ' + (passToggle.dataset.passCount || '') + ' passed checks';
        }
        return;
    }
    var showVal = t.closest('[data-show-validation]');
    if (showVal) {
        e.stopPropagation();
        var disclosure = showVal.closest('.catalog-popover');
        showValidation(showVal.dataset.showValidation, disclosure ? disclosure.firstElementChild : showVal);
        return;
    }
    var sysAct = t.closest('[data-ops-sys-action]');
    if (sysAct) { e.stopPropagation(); _opsDoAction(sysAct.dataset.opsSysAction); return; }
    var stopBtn = t.closest('[data-ops-stop]');
    if (stopBtn) { e.stopPropagation(); opsStop(stopBtn.dataset.opsStop); return; }
    var runItem = t.closest('[data-ops-run-slug]');
    if (runItem) { e.stopPropagation(); opsRun(runItem.dataset.opsRunSlug, runItem.dataset.opsRunMode); return; }
    var resumeBtn = t.closest('[data-ops-resume]');
    if (resumeBtn) { e.stopPropagation(); opsResumeRefresh(resumeBtn.dataset.opsResume); return; }
    var openRep = t.closest('[data-open-console-report]');
    if (openRep) { e.stopPropagation(); openConsoleReport(openRep.href, e, openRep.dataset.consoleReportTitle); return; }
    var toggleExp = t.closest('[data-ops-toggle-expand]');
    if (toggleExp) { e.stopPropagation(); opsToggleExpand(toggleExp.dataset.opsToggleExpand); return; }
    if (t.closest('.ops-secondary')) { e.stopPropagation(); return; }
    var dsToggle = t.closest('[data-ds-toggle]');
    if (dsToggle) { toggleDsSection(); return; }
    var dsDl = t.closest('[data-ds-download]');
    if (dsDl) { dsDownload(dsDl.dataset.dsDownload); return; }
});
document.addEventListener('change', function(e) {
    var input = e.target && e.target.closest ? e.target.closest('[data-ds-upload]') : null;
    if (input) dsSendUpload(input.dataset.dsUpload, input);
});

/* fw-theme one-time adoption (retired): theme is a per-studio property now
   (Studio.theme / StudioMembership.theme / Organization.default_theme, see
   apps.core.themes.resolve_studio_theme), not a single per-viewer global a
   browser-local localStorage key could ever have adopted into correctly --
   there is no one "the server preference" left to adopt fw-theme INTO. The
   retired global setter (apps.accounts.views.theme_set, POST
   /account/theme) this used to call is gone along with it. Nothing reads
   localStorage['fw-theme'] any more; a stale key left over from before this
   pass is simply inert.
*/

/* ══════════════════════════════════════════════════
   OPERATIONS VIEW
   ══════════════════════════════════════════════════ */
var _opsFilter = 'all';
var _opsSearchTimer = null;
var _localSearchTimer = null;
var _opsCatalogController = null;
var _opsCatalog = null;
/* The page lists every report the server returns in one read (up to
   TrellumOperations.ROW_CAP) and filters the way it always has. Only past the
   cap does search go to the server, so the rest stays reachable. */
var _opsTruncated = false;
var _OPS_STATUS_FIELDS = ['build_status', 'last_status', 'last_run', 'last_error', 'blocked_by', 'waiting', 'failing_source'];
/* A status observation newer than the request wins over the catalog's copy. */
function _opsMergeCatalogRows(rows, previous, startRevision) {
    var old = {};
    (previous || []).forEach(function(r) { old[r.slug] = r; });
    rows.forEach(function(row) {
        var prev = old[row.slug];
        if (!prev || !(prev._statusRev > startRevision)) return;
        _OPS_STATUS_FIELDS.forEach(function(k) { row[k] = prev[k]; });
        row._statusRev = prev._statusRev;
    });
    return rows;
}
/* The report list (the registry's job before the bounded reads). A newer
   request aborts the older one so a stale list can never render. */
function _opsFetchCatalog() {
    var startRevision = _opsStatusRevision;
    if (_opsCatalogController) _opsCatalogController.abort();
    var controller = new AbortController();
    _opsCatalogController = controller;
    var qs = TrellumOperations.rowsQuery(_opsTruncated ? searchQuery : '');
    return boundedFetch(apiUrl('/api/operations/catalog?' + qs.toString()), { cache: 'no-store', signal: controller.signal })
        .then(function(r) {
            return r.json().then(function(data) {
                if (!r.ok || data.state !== 'ready') throw new Error(data.message || 'Operations unavailable');
                return data;
            });
        })
        .then(function(data) {
            if (_opsCatalogController !== controller) throw new DOMException('superseded', 'AbortError');
            _opsCatalogController = null;
            _opsCatalog = data;
            var total = data.pagination ? data.pagination.total : 0;
            reports = _opsMergeCatalogRows((data.rows || []), reports, startRevision);
            if (total > TrellumOperations.ROW_CAP && !_opsTruncated) {
                _opsTruncated = true;
                if (searchQuery) return _opsFetchCatalog();
            }
            return data;
        });
}
function _opsFetchSources() {
    var qs = TrellumOperations.sourcesQuery(_dsServerSearch ? _dsSearch : '');
    return boundedFetch(apiUrl('/api/operations/sources?' + qs.toString()), { cache: 'no-store' })
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (data.state !== 'ready') throw new Error(data.message || 'Sources unavailable');
            var total = data.pagination ? data.pagination.total : 0;
            if (!_dsServerSearch && total > TrellumOperations.ROW_CAP) _dsServerSearch = true;
            _dsTotal = total;
            _dsSources = (data.rows || []).map(TrellumOperations.mapSource);
            return data;
        });
}
var _opsExpandedSlugs = {};
var _opsActiveTabs = {};
var _opsSelectedRunIds = {};
var _opsHistoryCache = {};
var _opsHistoryFailed = {};
var _opsOpenDiag = null;
var _opsLivePollers = {};
var _opsUserRoles = null;
var _opsSystemActions = {};
var _opsRenderSerial = 0;
var _opsStatusRevision = 0;
var _opsStatusCycle = 0;
var _opsStatusInFlight = false;
var _opsStatusTimer = null;
var _opsStatusDelay = 2000;
var _opsSystemStatusRequest = null;
var _opsSystemStatusController = null;
var _opsPageActive = true;
var _opsLiveRequests = {};
var _opsHistoryRequests = {};
var _opsHistoryInFlight = {};
/* The user's effective role in THIS studio comes from the server-rendered
   context (P.user.role: viewer|developer|admin); higher roles imply lower. */
function _studioRoleSet() {
    var role = (P && P.user && P.user.role) || 'viewer';
    if (role === 'admin') return new Set(['admin', 'developer', 'viewer']);
    if (role === 'developer') return new Set(['developer', 'viewer']);
    return new Set(['viewer']);
}
function opsEnsureRoles(cb) {
    if (_opsUserRoles === null) _opsUserRoles = _studioRoleSet();
    cb();
}
function opsHasRole() {
    for (var i = 0; i < arguments.length; i++) {
        if (_opsUserRoles && _opsUserRoles.has(arguments[i])) return true;
    }
    return false;
}

function renderOperations() {
    if (viewMode === 'ops' && !_opsTracked && typeof _opsResumeTracking === 'function') _opsResumeTracking();
    _opsRenderSerial++;
    Object.keys(_opsLivePollers).forEach(function(s) { clearInterval(_opsLivePollers[s]); });
    _opsLivePollers = {};
    opsEnsureRoles(function() { _renderOpsContent(); });
}

function _renderOpsContent() {
    var container = document.getElementById('content');
    var serial = _opsRenderSerial;
    var revision = _opsStatusRevision;
    var isCurrent = function() {
        return serial === _opsRenderSerial && revision === _opsStatusRevision
            && viewMode === 'ops' && _opsPageActive;
    };
    /* Check git sync status once to determine whether to show the button */
    var gitReady = window._gitSyncChecked
        ? Promise.resolve()
        : boundedFetch(apiUrl('/api/system/git/status')).then(function(r) { return r.json(); }).then(function(gs) {
            window._gitSyncConfigured = gs && gs.configured;
            window._gitStatus = gs || {};
            window._gitSyncChecked = true;
        }).catch(function() { window._gitSyncConfigured = false; window._gitSyncChecked = true; });

    gitReady.then(function() {
        /* The report list is the one required read; status, stats and sources
           never blank usable rows when they fail. */
        Promise.all([
            _opsFetchSystemStatus().catch(function() { return { running: {}, queue: [], max_concurrent: null }; }),
            _opsReadCatalog(),
            _opsFetchRunStats(isCurrent),
            _opsFetchSources().catch(function() {})
        ]).then(function(results) {
            if (!isCurrent()) return;
            var fileNotice = document.querySelector('[data-studio-files-status]');
            var fileStatus = (window._gitStatus || {}).files;
            if (fileNotice && fileStatus) {
                fileNotice.hidden = fileStatus.ready || fileStatus.state === 'unchecked';
                fileNotice.textContent = fileStatus.message || '';
            }
            var status = results[0];
            window._opsLatestStatus = status;
            _opsRetryCount = 0;
            clearTimeout(_opsRetryTimer);
            var focusedUpload = container.querySelector('[data-ds-upload]:focus');
            container.innerHTML = _buildOpsHTML(status, reports);
            signalCatalogReady(container);
            _opsBindEvents(status, reports);
            _restoreDsState();
            if (focusedUpload) {
                var replacement = container.querySelector('[data-ds-upload="' + CSS.escape(focusedUpload.dataset.dsUpload) + '"]');
                if (replacement) replacement.focus({ preventScroll: true });
            }
            _opsStartLivePollers(status);
        }).catch(function(error) {
            if (!isCurrent() || (error && error.name === 'AbortError')) return;
            /* Keep the rows already on screen and read again quietly. */
            if (!container.querySelector('[data-ops-row]')) {
                container.innerHTML = '<p class="ops-status-detail" role="status" style="padding:16px 0">Loading operations…</p>';
            }
            _opsScheduleRetry();
        });
    });
}

/* The read made at page load serves the first render only. */
var _opsBootReadAt = 0;
function _opsReadCatalog() {
    var fresh = _opsBootReadAt && Date.now() - _opsBootReadAt < 3000 && _opsCatalog && !(_opsTruncated && searchQuery);
    _opsBootReadAt = 0;
    return fresh ? Promise.resolve(_opsCatalog) : _opsFetchCatalog();
}

/* A failed read is retried by the page itself, backing off, never by a button. */
var _opsRetryTimer = null;
var _opsRetryCount = 0;
function _opsScheduleRetry() {
    clearTimeout(_opsRetryTimer);
    var delay = Math.min(2000 * Math.pow(2, _opsRetryCount), 30000);
    _opsRetryTimer = setTimeout(function() {
        _opsRetryTimer = null;
        if (viewMode !== 'ops' || !_opsPageActive) return;
        if (document.hidden) { _opsScheduleRetry(); return; }
        _opsRetryCount++;
        renderOperations();
    }, delay);
}

/* Per-slug run aggregates (duration/memory) for the Operations table.
   Kept in a module-level cache so table cells can be built synchronously;
   a fetch failure keeps the previous snapshot and cells degrade to em-dash. */
var _opsRunStats = {};
function _opsFetchSystemStatus() {
    if (_opsSystemStatusRequest) return _opsSystemStatusRequest;
    var controller = new AbortController();
    _opsSystemStatusController = controller;
    var timer = setTimeout(function() { controller.abort(); }, 8000);
    var request = studioFetch('/api/operations/status', { signal: controller.signal, cache: 'no-store' })
        .then(function(r) {
            if (!r.ok) throw new Error('Status request failed');
            return r.json();
        })
        .then(function(payload) {
            if (payload.state !== 'ready') throw new Error('Status unavailable');
            window._opsStatusPayload = payload;
            return TrellumOperations.statusToLegacy(payload, reports);
        })
        .finally(function() { clearTimeout(timer); });
    _opsSystemStatusRequest = request.finally(function() {
        if (_opsSystemStatusController === controller) {
            _opsSystemStatusController = null;
            _opsSystemStatusRequest = null;
        }
    });
    return _opsSystemStatusRequest;
}

function _opsFetchRunStats(isCurrent) {
    return boundedFetch(apiUrl('/api/operations/stats'), { cache: 'no-store' })
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (isCurrent && !isCurrent()) return false;
            _opsRunStats = (data && data.state === 'ready' && data.stats) || {};
            return true;
        })
        .catch(function() {});
}

function _buildOpsHTML(status, reportList) {
    /* Apply folder/category filter (same as cards/list views) */
    if (activeFolder === '_favorites') {
        reportList = reportList.filter(function(r) { return isFav(r.slug); });
    } else if (activeFolder === '_recent') {
        var recentOrder = getRecent();
        reportList = recentOrder.map(function(s) { return reportList.find(function(r) { return r.slug === s; }); }).filter(Boolean);
    } else if (activeFolder && activeFolder !== 'all') {
        reportList = reportList.filter(function(r) { return (r.category || 'Uncategorized') === activeFolder; });
    }

    /* Apply the catalog search field */
    var totalBeforeSearch = reportList.length;
    if (searchQuery) {
        var q = searchQuery.toLowerCase();
        reportList = reportList.filter(function(r) { return matchesSearch(r, q); });
    }

    updateSearchCount(reportList.length, totalBeforeSearch);
    var running = status.running || {};
    var queue = status.queue || [];
    var queueSlugs = queue.map(function(q) { return q.slug || q; });
    var counts = {total:reportList.length, running:0, queued:0, ok:0, error:0, oom:0, timeout:0, stopped:0, not_run:0, waiting:0};
    reportList.forEach(function(r) {
        var state = _opsReportState(r, running, queueSlugs);
        if (state === 'oom' || state === 'timeout') counts.error++;
        counts[state]++;
    });
    var uptime = status.server_uptime_seconds ? _fmtDuration(status.server_uptime_seconds) : '-';

    /* Keep Data Sources in one stable slot under System actions so attention
       changes never shove the summary strip up or down. */
    var dsAttention = _dsSources.filter(function(s) { return _DS_ATTENTION.indexOf(s.state) >= 0; }).length;
    if (dsAttention && !_dsTouched) _dsExpanded = true;
    var dsHtml = _dsSectionHTML(dsAttention);

    var html = '<div class="ops-summary">';
    html += _opsStat(counts.total, 'Reports', '');
    html += _opsStat(counts.running, 'Running', 'running');
    html += _opsStat(counts.queued, 'Queued', '');
    html += _opsStat(counts.waiting, 'Waiting for data source', 'warn');
    html += _opsStat(counts.ok, 'Succeeded', 'ok');
    html += _opsStat(counts.error, 'Failed', 'error');
    html += _opsStat(uptime, 'Uptime', '');
    html += '</div>';

    if (opsHasRole('developer', 'admin')) {
        html += '<div class="ops-actions"><span class="ops-actions-label">System</span>';
        if (opsHasRole('admin')) {
            html += '<div class="ops-run-dropdown catalog-popover">'
                + '<button type="button" class="ops-action-btn" id="opsSysRunTrigger" data-catalog-popover-trigger data-ops-sys-menu-toggle'
                + ' aria-controls="opsSysRunMenu" aria-expanded="false">&#9654; Run All Reports &#9662;</button>'
                + '<div class="ops-run-menu" id="opsSysRunMenu" role="group" aria-labelledby="opsSysRunTrigger">'
                + '<button type="button" class="ops-run-menu-item" data-ops-sys-action="run-all">&#9654; Run All<span class="ops-run-menu-hint">default cache</span></button>'
                + '<button type="button" class="ops-run-menu-item" data-ops-sys-action="run-all-fresh">&#8635; Run All Fresh<span class="ops-run-menu-hint">no cache</span></button>'
                + (IS_LOCAL ? '<button type="button" class="ops-run-menu-item" data-ops-sys-action="run-all-cached">&#9889; Run All Cached<span class="ops-run-menu-hint">fast</span></button>' : '')
                + '</div></div>';
            html += _opsActionBtn('stop-all', '&#9632; Stop All Running', 'danger');
            html += _opsActionBtn('clear-cache', 'Clear Query Cache');
        }
        var gs = window._gitStatus || {};
        if (window._gitSyncConfigured) {
            html += _opsActionBtn('git-sync', '&#8635; ' + (gs.publish_mode === 'manual' ? 'Check for changes' : 'Sync now'));
        }
        html += _opsActionBtn('refresh', _opsRefreshLabel());
        html += _opsActionBtn('server-log', '&#128196; Build activity');
        html += '</div>';
        if (window._gitSyncConfigured) html += _opsRepoCard(gs);
    }

    html += dsHtml;

    html += '<div class="ops-filters">';
    /* Count validation states */
    var vCounts = {healthy:0, v_warn:0, v_fail:0};
    reportList.forEach(function(r) {
        var v = r.validation && r.validation.summary;
        if (!v) return;
        if (v.fail > 0) vCounts.v_fail++;
        else if (v.warn > 0) vCounts.v_warn++;
        else vCounts.healthy++;
    });

    [['all','All',counts.total],['running','Running',counts.running],['queued','Queued',counts.queued],
     ['waiting','Waiting',counts.waiting],
     ['error','Failed',counts.error],['oom','Out of memory',counts.oom],['timeout','Timed out',counts.timeout],
     ['stopped','Stopped',counts.stopped],['ok','Success',counts.ok],['not_run','Not run',counts.not_run],
     ['v_fail','Validation Fails',vCounts.v_fail],['v_warn','Warnings',vCounts.v_warn],['healthy','No issues',vCounts.healthy]].forEach(function(f) {
        html += '<button class="ops-filter-pill' + (_opsFilter === f[0] ? ' active' : '') + '" data-ops-filter="' + f[0] + '" aria-pressed="' + (_opsFilter === f[0]) + '">'
            + f[1] + '<span class="ops-filter-count">' + f[2] + '</span></button>';
    });
    html += '</div>';

    html += '<div class="ops-table-wrap"><table class="ops-table"><thead><tr><th>Report</th><th>Data</th><th>Schedule</th><th>Status</th><th>Duration</th><th>Memory</th><th>Details</th><th>Actions</th></tr></thead><tbody>';
    reportList.forEach(function(r) {
        var isRunning = !!running[r.slug], isQueued = queueSlugs.indexOf(r.slug) >= 0;
        var expanded = !!_opsExpandedSlugs[r.slug];
        html += '<tr' + (expanded ? ' class="expanded"' : '') + ' data-ops-row="' + r.slug + '" aria-expanded="' + (expanded ? 'true' : 'false') + '"' + (_opsFilterMatches(r, running, queueSlugs) ? '' : ' hidden') + '>';
        html += '<td class="ops-report-cell" data-label="Report"><div class="ops-report-name">' + esc(r.name) + '</div><div class="ops-report-slug">' + (r.kind === 'analysis' ? 'Analysis' : 'Report') + ' · ' + esc(r.slug) + '</div></td>';
        html += '<td data-label="Data">' + _opsDataCell(r) + '</td>';
        html += '<td data-label="Schedule">' + _opsCronCell(r, status) + '</td>';
        html += '<td data-label="Status">' + _opsStatusCell(r, running, isQueued) + '</td>';
        html += '<td data-label="Duration">' + _opsDurationCell(r.slug) + '</td>';
        html += '<td data-label="Memory">' + _opsMemoryCell(r.slug) + '</td>';
        html += '<td data-label="Details">' + _opsDetailsCell(r) + '</td>';
        html += '<td class="ops-actions-cell" data-label="Actions">' + _opsActionsCell(r, isRunning, isQueued) + '</td>';
        html += '</tr>';
        if (expanded) {
            html += _opsBuildExpandRowHTML(r, status);
        }
    });
    html += '<tr data-ops-empty hidden><td colspan="8" style="text-align:center;color:var(--text3);padding:24px">No reports match this filter.'
        + (searchQuery ? '<div style="margin-top:12px"><button type="button" class="ui-btn ghost" data-clear-search>Clear search</button></div>' : '')
        + '</td></tr>';
    html += '</tbody></table></div>';
    if (_opsTruncated && _opsCatalog && _opsCatalog.pagination) {
        html += '<p class="ops-status-detail" style="padding:12px 0">Showing the first ' + reportList.length + ' of '
            + _opsCatalog.pagination.total + ' reports. Search to narrow the list.</p>';
    }
    return html;
}

/* Repository card: the remote head against what is published, from the
   git/status payload the sync button already gates on (fetched once per
   page; a git-sync action invalidates it so the next render re-reads). */
function _opsRepoCard(gs) {
    var manual = gs.publish_mode === 'manual', pending = gs.pending || null;
    var n = pending ? (pending.commits_total || (pending.commits || []).length) : 0;
    var files = gs.files || {};
    var state = files.state === 'missing' ? ['error', 'Studio files missing']
        : files.state === 'mismatch' ? ['error', 'Studio files need restoring']
        : gs.publishing ? ['running', 'Publishing…']
        : pending ? ['queued', n + ' commit' + (n === 1 ? '' : 's') + ' ahead']
        : files.ready ? ['success', 'Up to date']
        : ['queued', 'Files not checked'];
    var html = '<div class="ops-actions"><span class="ops-actions-label">Repository &middot; '
        + (manual ? 'Manual' : 'Automatic') + ' publishing</span>'
        + '<span class="ops-status ' + state[0] + '"><span class="ops-status-dot"></span>' + esc(state[1]) + '</span>';
    if (manual && pending && !gs.publishing) {
        html += '<a class="ops-action-btn" data-console-nav href="' + apiUrl('/settings/repo') + '">Review &amp; publish</a>';
    } else if (!manual && gs.last_published) {
        html += '<span class="ops-status-text">Last published ' + esc(_timeAgo(gs.last_published)) + '</span>';
    }
    return html + '</div>';
}
function _opsStat(v, label, cls) {
    return '<div class="ops-stat ' + cls + '"><div class="ops-stat-value">' + v + '</div><div class="ops-stat-label">' + label + '</div></div>';
}
function _opsActionBtn(id, label, cls) {
    return '<button type="button" class="ops-action-btn ' + (cls||'') + (_opsSystemActions[id]?' running':'') + '" data-ops-action="' + id + '"'
        + (id === 'server-log' ? ' aria-controls="serverLogDrawer"' : '') + '>' + label + '</button>';
}
function _opsDataCell(r) {
    if (r.live) {
        return '<span class="ops-data live" title="Runs live queries when opened — data is fetched at view time">'
            + '<span class="live-dot"></span>Live at view</span>';
    }
    return '<span class="ops-data static" title="Serves the snapshot baked into the last build">Static build</span>';
}
function _opsCronCell(r, status) {
    var cron = r.schedule || '';
    if (!cron) return '<span class="ops-cron">\u2014</span>';
    var label = cronLabel(cron);
    var next = r.refresh_suspended_at ? 'Auto-refresh paused' : '';
    (status.scheduled_jobs || []).forEach(function(j) {
        if (j.slug === r.slug && j.next_run) {
            var mins = Math.round((new Date(j.next_run) - new Date()) / 60000);
            if (mins > 0) next = 'next in ' + mins + 'm';
        }
    });
    return '<div class="ops-report-name" style="font-size:12px;font-weight:500">' + esc(label) + '</div>'
        + '<div class="ops-cron">' + esc(cron) + '</div>'
        + (next ? '<div class="ops-next-run">' + next + '</div>' : '');
}
function _opsStatusDetailHTML(text, rawTitle) {
    if (!text) return '<div class="ops-status-detail ops-status-detail-empty" aria-hidden="true">&nbsp;</div>';
    return '<div class="ops-status-detail" title="' + escAttr(rawTitle || text) + '">' + esc(text) + '</div>';
}
function _opsStatusCell(r, running, isQueued) {
    if ((window._opsRunPending || {})[r.slug]) {
        return '<div class="ops-status running"><span class="ops-status-dot"></span><span class="ops-status-text">Starting...</span></div>'
            + _opsStatusDetailHTML('');
    }
    if (running[r.slug]) {
        var el = Math.round(running[r.slug].elapsed_seconds || 0);
        return '<div class="ops-status running"><span class="ops-status-dot"></span><span class="ops-status-text">Running</span></div>'
            + _opsStatusDetailHTML(el + 's elapsed');
    }
    if (isQueued) {
        return '<div class="ops-status queued"><span class="ops-status-dot"></span><span class="ops-status-text">Queued</span></div>'
            + _opsStatusDetailHTML('');
    }
    var s = r.build_status || r.last_status || 'not_run';
    if (s === 'running' || s === 'starting') {
        return '<div class="ops-status running"><span class="ops-status-dot"></span><span class="ops-status-text">' + (s === 'starting' ? 'Starting...' : 'Running') + '</span></div>'
            + _opsStatusDetailHTML('');
    }
    if (s === 'queued') {
        return '<div class="ops-status queued"><span class="ops-status-dot"></span><span class="ops-status-text">Queued</span></div>'
            + _opsStatusDetailHTML('');
    }
    if (r.waiting) {
        /* Held before it started: not a failure of the build. */
        var blocked = (r.blocked_by || []).join(', ');
        return '<div class="ops-status waiting"><span class="ops-status-dot"></span><span class="ops-status-text">Waiting for data source</span></div>'
            + '<div class="ops-status-detail" title="' + escAttr(blocked) + '"><code>' + esc(blocked) + '</code></div>';
    }
    var labels = {success:'Success', error:'Failed', oom_killed:'Out of memory', timeout:'Timed out', stopped:'Stopped'};
    var label = labels[s] || 'Not run';
    var failure = s === 'error' ? sourceFailure(r.last_error) : null;
    if (failure) label += ' \u00b7 data source <code>' + esc(failure.name) + '</code>';
    var detail = '';
    var fullDetail = '';
    if (r.last_run) {
        detail = _timeAgo(r.last_run);
        fullDetail = detail;
        if (_opsIsFailedStatus(s) && r.last_error) {
            var errMsg = failure ? failure.message : r.last_error;
            fullDetail += ' \u2014 ' + errMsg;
            detail += ' \u2014 ' + errMsg.substring(0, 60);
        }
    }
    return '<div class="ops-status ' + s + '"><span class="ops-status-dot"></span><span class="ops-status-text">' + label + '</span></div>'
        + _opsStatusDetailHTML(detail, fullDetail);
}
function _opsDurationCell(slug) {
    var st = _opsRunStats[slug];
    if (!st || !st.agg || !st.agg.runs) return '<span class="ops-metric">\u2014</span>';
    var last = st.last || {};
    var main = last.duration_s != null ? _fmtDuration(last.duration_s) : '\u2014';
    var sub = st.agg.p95_duration_s != null ? 'p95 successful ' + _fmtDuration(st.agg.p95_duration_s) : '';
    return '<div class="ops-metric">' + main + '</div>'
        + (sub ? '<div class="ops-metric-sub">' + sub + '</div>' : '');
}
function _opsMemoryCell(slug) {
    var st = _opsRunStats[slug];
    if (!st || !st.agg || !st.agg.runs) return '<span class="ops-metric">\u2014</span>';
    var last = st.last || {};
    var main = _fmtMB(last.peak_memory_mb);
    var sub = st.agg.max_peak_memory_mb != null ? 'max observed ' + _fmtMB(st.agg.max_peak_memory_mb) : '';
    return '<div class="ops-metric" title="Observed peak memory of the latest completed run; not a configured limit">' + main + '</div>'
        + (sub ? '<div class="ops-metric-sub">' + sub + '</div>' : '');
}
function _opsDetailsCell(r) {
    if (!r.validation || !r.validation.summary) return '<span style="color:var(--text3);font-size:11px">\u2014</span>';
    var v = r.validation.summary;
    var html = '<button type="button" class="ops-details" data-show-validation="' + escAttr(r.slug) + '"'
        + ' aria-controls="validationDrawer" aria-label="View report details" title="View report details">';
    if (v.pass) html += '<span class="ops-details-badge pass">\u2713 ' + v.pass + '</span>';
    if (v.warn) html += '<span class="ops-details-badge warn">\u26A0 ' + v.warn + '</span>';
    if (v.fail) html += '<span class="ops-details-badge fail">\u2717 ' + v.fail + '</span>';
    html += '</button>';
    /* Show top 2 issues inline */
    // Suppressed checks are excluded from the ops-view chip list —
    // they're deliberately accepted, visible in the validation drawer only.
    var checks = (r.validation.checks || []).filter(function(c) {
        return (c.level === 'fail' || c.level === 'warn') && !c.suppressed;
    });
    if (checks.length > 0) {
        html += '<div style="margin-top:3px">';
        checks.slice(0, 2).forEach(function(c) {
            var cls = c.level === 'fail' ? 'fail' : 'warn';
            html += '<span class="ops-details-badge ' + cls + '" style="font-size:9px;padding:1px 4px;margin-right:2px">' + esc(c.id) + '</span>';
        });
        if (checks.length > 2) html += '<span style="font-size:9px;color:var(--text3)">+' + (checks.length - 2) + '</span>';
        html += '</div>';
    }
    return html;
}
function _opsStopButton(slug) {
    return '<button type="button" class="ops-row-btn stop" data-ops-stop="' + escAttr(slug) + '">Stop</button>';
}
function _opsRefreshActions(cell, report, isRunning, isQueued) {
    var active = document.activeElement;
    var focused = cell.contains(active);
    var focusId = focused && active.id;
    var primary = focused && (active.hasAttribute('data-ops-stop') || active.hasAttribute('data-ops-run-menu'));
    cell.innerHTML = _opsActionsCell(report, isRunning, isQueued);
    var next = focusId && cell.querySelector('#' + CSS.escape(focusId));
    if (!next && primary) next = cell.querySelector('[data-ops-stop], [data-ops-run-menu]');
    if (next) next.focus({preventScroll:true});
}
function _opsActionsCell(r, isRunning, isQueued) {
    if (r.native) return '<span class="muted">Frozen version · rebuild and delivery unavailable</span>';
    if (!opsHasRole('developer', 'admin')) return '';
    var h = '<div class="ops-row-actions">';
    var slug = escAttr(r.slug);
    if ((window._opsRunPending || {})[r.slug]) {
        h += '<button class="ops-row-btn" data-ops-starting disabled>Starting...</button>';
    } else if (isRunning || isQueued) {
        h += _opsStopButton(r.slug);
    } else {
        h += '<div class="ops-run-dropdown catalog-popover">'
            + '<button type="button" class="ops-row-btn" id="opsRunTrigger_' + slug + '" data-catalog-popover-trigger'
            + ' data-ops-run-menu="' + slug + '" aria-controls="opsRunMenu_' + slug + '" aria-expanded="false">&#9654; Run</button>'
            + '<div class="ops-run-menu" id="opsRunMenu_' + slug + '" role="group" aria-labelledby="opsRunTrigger_' + slug + '">'
            + '<button type="button" class="ops-run-menu-item" data-ops-run-slug="' + escAttr(r.slug) + '" data-ops-run-mode="normal">&#9654; Generate<span class="ops-run-menu-hint">default</span></button>'
            + '<button type="button" class="ops-run-menu-item" data-ops-run-slug="' + escAttr(r.slug) + '" data-ops-run-mode="fresh">&#8635; Fresh data<span class="ops-run-menu-hint">no cache</span></button>'
            + (IS_LOCAL ? '<button type="button" class="ops-run-menu-item" data-ops-run-slug="' + escAttr(r.slug) + '" data-ops-run-mode="force">&#9889; Cached only<span class="ops-run-menu-hint">fast</span></button>' : '')
            + '<button type="button" class="ops-run-menu-item" data-ops-run-slug="' + escAttr(r.slug) + '" data-ops-run-mode="debug">&#128269; Debug run<span class="ops-run-menu-hint">verbose + cache</span></button>'
            + '<button type="button" class="ops-run-menu-item" data-ops-run-slug="' + escAttr(r.slug) + '" data-ops-run-mode="debug-fresh">&#128269; Debug fresh<span class="ops-run-menu-hint">verbose + no cache</span></button>'
            + '</div></div>';
    }
    if (r.refresh_suspended_at) {
        h += '<button type="button" class="ops-row-btn" data-ops-resume="' + escAttr(r.slug) + '"'
            + ' title="Rebuild now and restart the refresh schedule">Resume</button>';
    }
    h += '<details class="ops-secondary catalog-popover">'
        + '<summary class="ops-row-btn" id="opsMoreTrigger_' + slug + '" data-catalog-popover-trigger'
        + ' aria-controls="opsMoreMenu_' + slug + '" aria-expanded="false">More</summary>'
        + '<div class="ops-secondary-menu" id="opsMoreMenu_' + slug + '" role="group" aria-labelledby="opsMoreTrigger_' + slug + '">';
    if (canOpen(r)) {
        var entry = r.html_entry || 'index.html';
        var href = consoleReportUrl(apiUrl('/r/' + r.slug + '/' + (r.native ? '' : entry)));
        h += '<a class="ops-row-btn" href="' + escAttr(href) + '" data-console-report-title="'
            + escAttr(r.name) + '" data-open-console-report'
            + ' title="Open report">Open</a>';
    }
    h += '<button type="button" class="ops-row-btn" data-ops-toggle-expand="' + escAttr(r.slug) + '" title="Toggle log">Log</button>';
    if (r.validation && r.validation.summary) {
        var vs = r.validation.summary;
        var hStyle = '';
        if (vs.fail > 0) hStyle = ' style="color:var(--red);border-color:var(--red)"';
        else if (vs.warn > 0) hStyle = ' style="color:var(--warn);border-color:var(--warn)"';
        else hStyle = ' style="color:var(--green);border-color:var(--green)"';
        h += '<button type="button" class="ops-row-btn"' + hStyle + ' data-show-validation="' + slug
            + '" aria-controls="validationDrawer" title="Report details">Details</button>';
    }
    return h + '</div></details></div>';
}
function _opsTerminal(slug, mode, title) {
    var cls = mode === 'error' ? ' error' : '';
    var bodyClass = mode === 'live' || mode === 'starting' ? ' live' : '';
    return '<div class="ops-terminal' + cls + '" id="opsTerm_' + slug + '">'
        + '<div class="ops-terminal-header"><div class="ops-terminal-dots"><span></span><span></span><span></span></div>'
        + '<span class="ops-terminal-title">' + esc(title) + '</span>'
        + '<select class="ops-terminal-run-select" id="opsRunSelect_' + slug + '" data-ops-run-select="' + escAttr(slug) + '" aria-label="Select run log" hidden></select>'
        + '</div>'
        + '<div class="ops-terminal-body' + bodyClass + '" id="opsTermBody_' + slug + '">' + (mode === 'queued' ? '(queued...)' : (mode === 'starting' ? '(starting...)' : 'Loading...')) + '</div></div>';
}
function _opsHealthSummary(r, status, history) {
    var running = (status && status.running) || {};
    var queueSlugs = ((status && status.queue) || []).map(function(q) { return q.slug || q; });
    var isRunning = !!running[r.slug];
    var isQueued = queueSlugs.indexOf(r.slug) >= 0;
    var isStarting = !!((window._opsRunPending || {})[r.slug]) && !isRunning && !isQueued;
    var st = _opsRunStats[r.slug];
    var metaParts = [];
    if (st && st.agg && st.agg.p95_duration_s != null) metaParts.push('p95 ' + _fmtDuration(st.agg.p95_duration_s));
    if (st && st.agg && st.agg.max_peak_memory_mb != null) metaParts.push(_fmtMB(st.agg.max_peak_memory_mb));
    var meta = metaParts.join(' \u00b7 ');
    if (isStarting) return { level: 'running', text: 'Starting build\u2026', meta: meta };
    if (isRunning) {
        var el = Math.round(running[r.slug].elapsed_seconds || 0);
        return { level: 'running', text: 'Building live \u00b7 ' + el + 's elapsed', meta: meta };
    }
    if (isQueued) return { level: 'queued', text: 'Queued for worker', meta: meta };
    if (r.waiting) {
        var blocked = (r.blocked_by || []).join(', ');
        return { level: 'warn', text: 'Waiting for data source' + (blocked ? ': ' + blocked : ''), meta: meta };
    }
    var latest = history && history.length ? history[0] : null;
    var rec = (latest && latest.recovery) || {};
    var failCount = 0;
    if (history && history.length) {
        history.forEach(function(h) { if (_opsIsFailedStatus(h.status)) failCount++; });
    }
    var buildStatus = r.build_status || r.last_status || (latest && latest.status) || 'not_run';
    if (buildStatus === 'finishing') return { level: 'running', text: 'Finishing build\u2026', meta: meta };
    if (buildStatus === 'running' || buildStatus === 'starting') return { level: 'running', text: 'Building live\u2026', meta: meta };
    if (buildStatus === 'queued') return { level: 'queued', text: 'Queued for worker', meta: meta };
    if (rec.state === 'pending' || rec.state === 'running') {
        var recMsg = rec.state === 'running' ? 'Automatic retry running' : 'Automatic retry pending';
        if (rec.attempt != null) recMsg += ' \u00b7 ' + rec.attempt + ' of 2 retries used';
        return { level: 'warn', text: recMsg, meta: meta };
    }
    if (rec.state === 'unconfirmed') {
        return { level: 'warn', text: 'Previous outcome unconfirmed; no automatic replay', meta: meta };
    }
    if (_opsIsFailedStatus(buildStatus)) {
        var err = r.last_error ? ' \u00b7 ' + r.last_error.substring(0, 90) : '';
        var suffix = failCount > 1 ? ' (' + failCount + ' of ' + history.length + ' recent failed)' : '';
        return { level: 'error', text: 'Last run failed' + suffix + err, meta: meta };
    }
    if (history === undefined && !_opsHistoryFailed[r.slug] && (buildStatus === 'success' || r.last_run)) {
        return { level: buildStatus === 'success' ? 'ok' : 'idle', text: 'Checking recent runs\u2026', meta: meta };
    }
    if (buildStatus === 'success') {
        var v = r.validation && r.validation.summary;
        if (v && v.fail > 0) return { level: 'error', text: 'Built OK \u00b7 ' + v.fail + ' validation ' + (v.fail === 1 ? 'failure' : 'failures'), meta: meta };
        if (v && v.warn > 0) return { level: 'warn', text: 'Built OK \u00b7 ' + v.warn + ' validation ' + (v.warn === 1 ? 'warning' : 'warnings'), meta: meta };
        if (history && history.length) {
            if (failCount > 0) return { level: 'ok', text: 'Latest OK \u00b7 ' + failCount + ' of ' + history.length + ' recent runs failed', meta: meta };
            return { level: 'ok', text: 'Healthy \u00b7 ' + history.length + '/' + history.length + ' recent runs OK', meta: meta };
        }
        return { level: 'ok', text: 'Last run succeeded' + (r.last_run ? ' ' + _timeAgo(r.last_run) : ''), meta: meta };
    }
    if (buildStatus === 'stopped') return { level: 'warn', text: 'Last run was stopped', meta: meta };
    return { level: 'idle', text: 'Not run yet', meta: meta };
}
function _opsHealthStripInnerHTML(info) {
    var icons = { ok: '\u2713', error: '\u2717', warn: '\u26A0', running: '\u25CF', queued: '\u25CB', idle: '\u2014' };
    return '<span class="ops-health-msg"><span class="ops-health-icon" aria-hidden="true">' + (icons[info.level] || '') + '</span>'
        + '<span class="ops-health-text">' + esc(info.text) + '</span></span>'
        + (info.meta ? '<span class="ops-health-meta">' + esc(info.meta) + '</span>' : '');
}
function _opsUpdateHealthStrip(slug, status, history) {
    var strip = document.getElementById('opsHealth_' + slug);
    if (!strip) return;
    var r = reports.find(function(x) { return x.slug === slug; });
    if (!r) return;
    var hist = history !== undefined ? history : _opsHistoryCache[slug];
    var info = _opsHealthSummary(r, status || window._opsLatestStatus || {}, hist);
    strip.className = 'ops-health-strip ' + info.level;
    strip.innerHTML = _opsHealthStripInnerHTML(info);
}
function _opsRunsBadgeInfo(history) {
    if (!history) return { cls: '', text: '\u2026' };
    if (!history.length) return { cls: '', text: '0' };
    var latest = history[0] || {};
    var rec = (latest.recovery || {}).state;
    if (rec === 'pending' || rec === 'running') return { cls: 'warn', text: 'Retry' };
    if (rec === 'unconfirmed') return { cls: 'warn', text: 'Unconfirmed' };
    var failed = 0;
    history.forEach(function(h) { if (_opsIsFailedStatus(h.status)) failed++; });
    if (failed > 0) return { cls: 'err', text: failed + ' err' };
    return { cls: 'ok', text: history.length + ' OK' };
}
function _opsUpdateRunsBadge(slug, history) {
    var badge = document.getElementById('opsRunsBadge_' + slug);
    if (!badge) return;
    var info = _opsRunsBadgeInfo(history);
    badge.className = 'ops-tab-badge' + (info.cls ? ' ' + info.cls : '');
    badge.textContent = info.text;
}
function _opsPopulateRunSelect(slug, history) {
    var select = document.getElementById('opsRunSelect_' + slug);
    if (!select) return;
    var runsWithId = (history || []).filter(function(h) { return !!h.id; });
    if (!runsWithId.length) {
        select.hidden = true;
        return;
    }
    var status = window._opsLatestStatus || {};
    var isRunning = !!((status.running || {})[slug]);
    var currentVal = _opsSelectedRunIds[slug] || '';
    var opts = '<option value="">' + (isRunning ? '\u25CF Live tail' : 'Latest run') + '</option>';
    runsWithId.forEach(function(h, idx) {
        var started = h.started_at || h.created_at;
        var ago = started ? _timeAgo(started) : ('Run ' + (runsWithId.length - idx));
        var label = ago + ' \u00b7 ' + _opsStatusLabel(h.status) + (h.duration_seconds != null ? ' (' + _fmtDuration(h.duration_seconds) + ')' : '');
        opts += '<option value="' + escAttr(h.id) + '"' + (currentVal === h.id ? ' selected' : '') + '>' + esc(label) + '</option>';
    });
    select.innerHTML = opts;
    select.value = currentVal;
    select.hidden = false;
}
function _opsInfoBadgeHTML(r) {
    var v = r.validation && r.validation.summary;
    if (!v) return '';
    if (v.fail > 0) return '<span class="ops-tab-badge err">' + v.fail + ' fail</span>';
    if (v.warn > 0) return '<span class="ops-tab-badge warn">' + v.warn + ' warn</span>';
    return '<span class="ops-tab-badge ok">OK</span>';
}
function _opsInfoPaneHTML(r) {
    var html = '<div class="ops-info-pane">';
    html += '<div class="ops-info-meta">';
    if (r.framework_version) html += '<span>Framework: <strong>' + esc(r.framework_version) + '</strong></span>';
    if (r.last_run) html += '<span>Last run: <strong>' + esc(r.last_run.replace('T', ' ').substring(0, 19)) + ' UTC</strong></span>';
    if (r.schedule) html += '<span>Schedule: <code>' + esc(r.schedule) + '</code></span>';
    html += '<span>Mode: <strong>' + (r.live ? 'Live at view' : 'Static build') + '</strong></span>';
    html += '</div>';
    if (r.description) html += '<p class="ops-info-desc">' + esc(r.description) + '</p>';
    var v = r.validation && r.validation.summary;
    if (v) {
        var checks = (r.validation.checks || []).filter(function(c) {
            return (c.level === 'fail' || c.level === 'warn') && !c.suppressed;
        });
        html += '<div class="ops-info-checks">';
        html += '<div class="ops-info-checks-head"><span>Validation: '
            + (v.pass || 0) + ' passed'
            + (v.warn ? ' \u00b7 ' + v.warn + ' warnings' : '')
            + (v.fail ? ' \u00b7 ' + v.fail + ' failed' : '')
            + '</span>'
            + '<button type="button" class="ops-row-btn" data-show-validation="' + escAttr(r.slug) + '">Open full details</button></div>';
        if (checks.length) {
            html += '<ul class="ops-info-check-list">';
            checks.slice(0, 8).forEach(function(c) {
                var cls = c.level === 'fail' ? 'fail' : 'warn';
                html += '<li><span class="ops-details-badge ' + cls + '">' + esc(c.id || c.level) + '</span> ' + esc(c.message || c.title || '') + '</li>';
            });
            html += '</ul>';
        } else {
            html += '<p class="ops-history-empty">No active warnings or failures.</p>';
        }
        html += '</div>';
    }
    return html + '</div>';
}
function _opsBuildExpandRowHTML(r, status) {
    var running = (status && status.running) || {};
    var queueSlugs = ((status && status.queue) || []).map(function(q) { return q.slug || q; });
    var isRunning = !!running[r.slug], isQueued = queueSlugs.indexOf(r.slug) >= 0;
    var isStarting = !!((window._opsRunPending || {})[r.slug]) && !isRunning && !isQueued;
    var mode = isRunning ? 'live' : (isQueued ? 'queued' : (isStarting ? 'starting' : (_opsIsFailedStatus(r.build_status || r.last_status) ? 'error' : 'log')));
    var title = isRunning ? 'Running' : (isQueued ? 'Queued' : (isStarting ? 'Starting' : (_opsIsFailedStatus(r.build_status || r.last_status) ? 'Failed' : 'Last run')));
    var activeTab = _opsActiveTabs[r.slug] || 'terminal';
    var cachedHistory = _opsHistoryCache[r.slug];
    var health = _opsHealthSummary(r, status, cachedHistory);
    var badge = _opsRunsBadgeInfo(cachedHistory);
    return '<tr class="ops-expand-row" data-ops-expand="' + escAttr(r.slug) + '"><td colspan="8">'
        + '<div class="ops-panel" data-ops-panel="' + escAttr(r.slug) + '">'
        + '<div class="ops-health-strip ' + health.level + '" id="opsHealth_' + escAttr(r.slug) + '">'
        + _opsHealthStripInnerHTML(health) + '</div>'
        + '<div class="ops-panel-tabs" role="tablist" aria-label="Details for ' + escAttr(r.name || r.slug) + '">'
        + '<button type="button" id="opsTabBtnTerm_' + escAttr(r.slug) + '" class="ops-panel-tab' + (activeTab === 'terminal' ? ' active' : '') + '" role="tab" aria-selected="' + (activeTab === 'terminal' ? 'true' : 'false') + '" tabindex="' + (activeTab === 'terminal' ? '0' : '-1') + '" aria-controls="opsTabTerm_' + escAttr(r.slug) + '" data-ops-tab="terminal" data-ops-slug="' + escAttr(r.slug) + '">Terminal</button>'
        + '<button type="button" id="opsTabBtnRuns_' + escAttr(r.slug) + '" class="ops-panel-tab' + (activeTab === 'runs' ? ' active' : '') + '" role="tab" aria-selected="' + (activeTab === 'runs' ? 'true' : 'false') + '" tabindex="' + (activeTab === 'runs' ? '0' : '-1') + '" aria-controls="opsTabRuns_' + escAttr(r.slug) + '" data-ops-tab="runs" data-ops-slug="' + escAttr(r.slug) + '">Runs <span class="ops-tab-badge' + (badge.cls ? ' ' + badge.cls : '') + '" id="opsRunsBadge_' + escAttr(r.slug) + '">' + esc(badge.text) + '</span></button>'
        + '<button type="button" id="opsTabBtnInfo_' + escAttr(r.slug) + '" class="ops-panel-tab' + (activeTab === 'info' ? ' active' : '') + '" role="tab" aria-selected="' + (activeTab === 'info' ? 'true' : 'false') + '" tabindex="' + (activeTab === 'info' ? '0' : '-1') + '" aria-controls="opsTabInfo_' + escAttr(r.slug) + '" data-ops-tab="info" data-ops-slug="' + escAttr(r.slug) + '">Checks &amp; Info ' + _opsInfoBadgeHTML(r) + '</button>'
        + '</div>'
        + '<div class="ops-panel-body">'
        + '<div class="ops-panel-pane ops-panel-pane-terminal" id="opsTabTerm_' + escAttr(r.slug) + '" role="tabpanel" aria-labelledby="opsTabBtnTerm_' + escAttr(r.slug) + '" data-ops-pane="terminal"' + (activeTab === 'terminal' ? '' : ' hidden') + '>'
        + _opsTerminal(r.slug, mode, title + ' \u2014 ' + r.slug)
        + '</div>'
        + '<div class="ops-panel-pane" id="opsTabRuns_' + escAttr(r.slug) + '" role="tabpanel" aria-labelledby="opsTabBtnRuns_' + escAttr(r.slug) + '" data-ops-pane="runs"' + (activeTab === 'runs' ? '' : ' hidden') + '>'
        + '<div class="ops-run-history" id="opsHist_' + escAttr(r.slug) + '">Loading run history\u2026</div>'
        + '</div>'
        + '<div class="ops-panel-pane" id="opsTabInfo_' + escAttr(r.slug) + '" role="tabpanel" aria-labelledby="opsTabBtnInfo_' + escAttr(r.slug) + '" data-ops-pane="info"' + (activeTab === 'info' ? '' : ' hidden') + '>'
        + _opsInfoPaneHTML(r)
        + '</div>'
        + '</div></div></td></tr>';
}
function _opsSwitchTab(slug, tabName) {
    _opsActiveTabs[slug] = tabName;
    var panel = document.querySelector('.ops-panel[data-ops-panel="' + CSS.escape(slug) + '"]');
    if (!panel) return;
    panel.querySelectorAll('[data-ops-tab]').forEach(function(btn) {
        var on = btn.dataset.opsTab === tabName;
        btn.classList.toggle('active', on);
        btn.setAttribute('aria-selected', on ? 'true' : 'false');
        btn.setAttribute('tabindex', on ? '0' : '-1');
    });
    panel.querySelectorAll('[data-ops-pane]').forEach(function(pane) {
        pane.hidden = pane.dataset.opsPane !== tabName;
    });
}
function _opsSelectRunLog(slug, runId) {
    _opsSelectedRunIds[slug] = runId || null;
    var select = document.getElementById('opsRunSelect_' + slug);
    if (select) select.value = runId || '';
    var runsPane = document.getElementById('opsTabRuns_' + slug);
    var active = document.activeElement;
    var focusInRuns = !!(runsPane && active && runsPane.contains(active));
    _opsSwitchTab(slug, 'terminal');
    if (focusInRuns || !document.activeElement || document.activeElement === document.body) {
        var focusTarget = (select && !select.hidden) ? select : document.getElementById('opsTabBtnTerm_' + slug);
        if (focusTarget && focusTarget.isConnected) focusTarget.focus({ preventScroll: true });
    }
    if (runId) {
        if (_opsLivePollers[slug]) { clearInterval(_opsLivePollers[slug]); delete _opsLivePollers[slug]; }
        _opsLoadLog(slug, runId);
        return;
    }
    var status = window._opsLatestStatus || {};
    if ((window._opsRunPending || {})[slug]) _opsSetTerminalState(slug, 'Starting', false, '(starting...)');
    else if ((status.running || {})[slug]) {
        _opsSetTerminalState(slug, 'Running', false, 'Loading...');
        _opsStartLivePoll(slug);
    } else if ((status.queue || []).some(function(item) { return (item.slug || item) === slug; })) {
        _opsSetTerminalState(slug, 'Queued', false, '(queued...)');
    } else {
        _opsLoadLog(slug);
    }
}
function _opsBindExpandRow(slug) {
    var panel = document.querySelector('.ops-panel[data-ops-panel="' + CSS.escape(slug) + '"]');
    if (!panel) return;
    var tabButtons = Array.from(panel.querySelectorAll('[data-ops-tab]'));
    tabButtons.forEach(function(btn, index) {
        btn.addEventListener('click', function(e) {
            e.stopPropagation();
            _opsSwitchTab(slug, this.dataset.opsTab);
        });
        btn.addEventListener('keydown', function(e) {
            var next = -1;
            if (e.key === 'ArrowRight') next = (index + 1) % tabButtons.length;
            else if (e.key === 'ArrowLeft') next = (index - 1 + tabButtons.length) % tabButtons.length;
            else if (e.key === 'Home') next = 0;
            else if (e.key === 'End') next = tabButtons.length - 1;
            if (next >= 0) {
                e.preventDefault();
                _opsSwitchTab(slug, tabButtons[next].dataset.opsTab);
                tabButtons[next].focus();
            }
        });
    });
    var select = document.getElementById('opsRunSelect_' + slug);
    if (select) {
        select.addEventListener('click', function(e) { e.stopPropagation(); });
        select.addEventListener('change', function(e) {
            e.stopPropagation();
            _opsSelectRunLog(slug, this.value);
        });
    }
    var hist = document.getElementById('opsHist_' + slug);
    if (hist) {
        hist.addEventListener('click', function(e) {
            var diagBtn = e.target.closest('[data-ops-diag-run]');
            if (diagBtn) {
                e.stopPropagation();
                _opsOpenDiagDialog(slug, diagBtn.dataset.opsDiagRun, diagBtn);
                return;
            }
            var btn = e.target.closest('[data-ops-view-run]');
            if (!btn) return;
            e.stopPropagation();
            _opsSelectRunLog(slug, btn.dataset.opsViewRun);
        });
    }
}
function _opsStartExpandLoads(slug, status) {
    var selectedRun = _opsSelectedRunIds[slug];
    if (selectedRun) {
        _opsLoadLog(slug, selectedRun);
    } else if ((window._opsRunPending || {})[slug]) {
        _opsSetTerminalState(slug, 'Starting', false, '(starting...)');
    } else if ((status.running || {})[slug]) {
        _opsStartLivePoll(slug);
    } else if ((status.queue || []).some(function(item) { return (item.slug || item) === slug; })) {
        _opsSetTerminalState(slug, 'Queued', false, '(queued...)');
    } else {
        _opsLoadLog(slug);
    }
    _opsLoadHistory(slug);
}
function _opsExpandInPlace(slug) {
    var row = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"]');
    var r = reports.find(function(x) { return x.slug === slug; });
    if (!row || !r) {
        _opsExpandedSlugs[slug] = true;
        renderOperations();
        return;
    }
    _opsExpandedSlugs[slug] = true;
    _opsActiveTabs[slug] = 'terminal';
    delete _opsSelectedRunIds[slug];
    row.classList.add('expanded');
    row.setAttribute('aria-expanded', 'true');
    var existing = row.nextElementSibling;
    if (existing && existing.classList.contains('ops-expand-row')) existing.remove();
    var status = window._opsLatestStatus || { running: {}, queue: [] };
    row.insertAdjacentHTML('afterend', _opsBuildExpandRowHTML(r, status));
    var inserted = row.nextElementSibling;
    if (inserted && inserted.classList.contains('ops-expand-row') && row.hidden) inserted.hidden = true;
    _opsBindExpandRow(slug);
    _opsStartExpandLoads(slug, status);
}
function _opsCollapseInPlace(slug) {
    delete _opsExpandedSlugs[slug];
    delete _opsActiveTabs[slug];
    delete _opsSelectedRunIds[slug];
    if (_opsLivePollers[slug]) { clearInterval(_opsLivePollers[slug]); delete _opsLivePollers[slug]; }
    var row = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"]');
    if (!row) { renderOperations(); return; }
    row.classList.remove('expanded');
    row.setAttribute('aria-expanded', 'false');
    var next = row.nextElementSibling;
    if (next && next.classList.contains('ops-expand-row')) next.remove();
}
function _opsSetTerminalState(slug, title, failed, body) {
    var terminal = document.getElementById('opsTerm_' + slug);
    var heading = terminal && terminal.querySelector('.ops-terminal-title');
    var output = document.getElementById('opsTermBody_' + slug);
    if (terminal) terminal.classList.toggle('error', !!failed);
    if (heading) heading.textContent = title + ' — ' + slug;
    if (output) output.classList.toggle('live', title === 'Running' || title === 'Starting');
    if (output && body != null) {
        output.textContent = body;
    }
}
function _opsIsFailedStatus(status) {
    return ['error', 'oom_killed', 'timeout'].indexOf(status) >= 0;
}
function _opsReportState(r, running, queueSlugs) {
    if ((window._opsRunPending || {})[r.slug] || running[r.slug]) return 'running';
    if (queueSlugs.indexOf(r.slug) >= 0) return 'queued';
    var status = r.build_status || r.last_status || 'not_run';
    if (status === 'running' || status === 'starting') return 'running';
    if (status === 'queued') return 'queued';
    if (r.waiting) return 'waiting';
    if (status === 'success') return 'ok';
    if (status === 'oom_killed') return 'oom';
    if (status === 'timeout') return 'timeout';
    if (status === 'stopped') return 'stopped';
    if (status === 'error') return 'error';
    return 'not_run';
}
function _opsFilterMatches(r, running, queueSlugs) {
    var state = _opsReportState(r, running, queueSlugs);
    if (_opsFilter === 'error') return ['error', 'oom', 'timeout'].indexOf(state) >= 0;
    if (_opsFilter === 'oom') return state === 'oom';
    if (_opsFilter === 'timeout') return state === 'timeout';
    if (_opsFilter === 'stopped') return state === 'stopped';
    if (_opsFilter === 'ok') return state === 'ok';
    if (_opsFilter === 'v_fail' || _opsFilter === 'v_warn' || _opsFilter === 'healthy') {
        var v = r.validation && r.validation.summary;
        if (_opsFilter === 'v_fail') return !!(v && v.fail > 0);
        if (_opsFilter === 'v_warn') return !!(v && v.warn > 0 && (!v.fail || v.fail === 0));
        return !!(v && (!v.fail || v.fail === 0) && (!v.warn || v.warn === 0));
    }
    return _opsFilter === 'all' || state === _opsFilter;
}
function _opsFocusedRowSlug() {
    var owner = document.activeElement && document.activeElement.closest('[data-ops-row], .ops-expand-row');
    if (owner && owner.classList.contains('ops-expand-row')) owner = owner.previousElementSibling;
    return owner && owner.dataset.opsRow;
}
function _opsApplyFilterToRows(status, focusedSlug) {
    var running = (status && status.running) || {};
    window._opsLatestStatus = status || window._opsLatestStatus || {};
    var queueSlugs = ((status && status.queue) || []).map(function(q) { return q.slug || q; });
    var openPopover = getOpenCatalogPopover();
    var counts = {running:0, queued:0, waiting:0, error:0, oom:0, timeout:0, stopped:0, ok:0, not_run:0};
    document.querySelectorAll('[data-ops-row]').forEach(function(row) {
        var r = reports.find(function(item) { return item.slug === row.dataset.opsRow; });
        if (!r) return;
        var state = _opsReportState(r, running, queueSlugs);
        if (counts[state] != null) counts[state]++;
        if (state === 'oom' || state === 'timeout') counts.error++;
        var visible = _opsFilterMatches(r, running, queueSlugs);
        var details = row.nextElementSibling;
        if (details && !details.classList.contains('ops-expand-row')) details = null;
        if (!visible && (row.contains(document.activeElement) || (details && details.contains(document.activeElement)) || focusedSlug === row.dataset.opsRow)) {
            var activePill = document.querySelector('[data-ops-filter="' + _opsFilter + '"]');
            if (activePill) activePill.focus({preventScroll:true});
        }
        if (!visible && openPopover && row.contains(openPopover)) setCatalogPopoverOpen(openPopover, false);
        row.hidden = !visible;
        if (details) details.hidden = !visible;
    });
    Object.keys(counts).forEach(function(state) {
        var pill = document.querySelector('[data-ops-filter="' + state + '"] .ops-filter-count');
        if (pill) pill.textContent = counts[state];
    });
    document.querySelectorAll('[data-ops-filter]').forEach(function(pill) {
        pill.classList.toggle('active', pill.dataset.opsFilter === _opsFilter);
        pill.setAttribute('aria-pressed', pill.dataset.opsFilter === _opsFilter ? 'true' : 'false');
    });
    var anyVisible = Array.from(document.querySelectorAll('[data-ops-row]')).some(function(row) { return !row.hidden; });
    var empty = document.querySelector('[data-ops-empty]');
    if (empty) empty.hidden = anyVisible;
}
function _opsBindEvents(status, reportList) {
    document.querySelectorAll('[data-ops-filter]').forEach(function(b) {
        b.addEventListener('click', function() { _opsFilter = this.dataset.opsFilter; _opsApplyFilterToRows(window._opsLatestStatus || status); });
    });
    document.querySelectorAll('[data-ops-action]').forEach(function(b) {
        b.addEventListener('click', function() { _opsDoAction(this.dataset.opsAction, this); });
    });
    document.querySelectorAll('[data-ops-row]').forEach(function(tr) {
        tr.addEventListener('click', function(e) {
            var hit = e.target && e.target.closest ? e.target.closest(
                'button, a, summary, .ops-secondary, .ops-run-dropdown, [data-show-validation], '
                + '[data-ops-toggle-expand], [data-ops-run-menu], [data-ops-run-slug], '
                + '[data-ops-stop], [data-ops-resume], [data-open-console-report]'
            ) : null;
            if (hit) return;
            opsToggleExpand(this.dataset.opsRow);
        });
    });
    Object.keys(_opsExpandedSlugs).forEach(function(slug) {
        _opsBindExpandRow(slug);
        _opsStartExpandLoads(slug, status);
    });
    _opsApplyFilterToRows(status);
}
function _opsAbortHistory(slug) {
    _opsHistoryRequests[slug] = (_opsHistoryRequests[slug] || 0) + 1;
    if (_opsHistoryInFlight[slug]) _opsHistoryInFlight[slug].controller.abort();
    delete _opsHistoryInFlight[slug];
}
function _opsHistoryVisible(slug, el) {
    if (!(_opsPageActive && viewMode === 'ops' && !document.hidden && _opsExpandedSlugs[slug] && el && el.isConnected)) return false;
    var expandRow = el.closest('.ops-expand-row');
    if (expandRow) return !expandRow.hidden && !expandRow.parentElement.closest('[hidden]');
    return !el.closest('[hidden]');
}
function _opsLoadHistory(slug) {
    var el = document.getElementById('opsHist_' + slug);
    if (!_opsHistoryVisible(slug, el)) return Promise.resolve();
    var pending = _opsHistoryInFlight[slug];
    if (pending && pending.element === el) return pending.promise;
    if (pending) _opsAbortHistory(slug);
    if (!el._historyPayload) el._historyNeedsPoll = true;
    var requestId = (_opsHistoryRequests[slug] || 0) + 1;
    _opsHistoryRequests[slug] = requestId;
    var entry = {controller: new AbortController(), element: el};
    _opsHistoryInFlight[slug] = entry;
    var revision = _opsStatusRevision;
    function isCurrent() {
        return _opsHistoryRequests[slug] === requestId && revision === _opsStatusRevision
            && _opsHistoryVisible(slug, el) && document.getElementById('opsHist_' + slug) === el;
    }
    entry.promise = boundedFetch(apiUrl('/api/reports/' + encodeURIComponent(slug) + '/status'),
        {signal: entry.controller.signal, cache: 'no-store'})
        .then(function(r) { if (!r.ok) throw new Error('History unavailable'); return r.json(); })
        .then(function(data) {
            if (!isCurrent()) return;
            var history = data.history || [];
            var agg = data.aggregates || {};
            delete _opsHistoryFailed[slug];
            _opsHistoryCache[slug] = history;
            _opsUpdateRunsBadge(slug, history);
            _opsUpdateHealthStrip(slug, window._opsLatestStatus || {}, history);
            _opsPopulateRunSelect(slug, history);
            var payload = JSON.stringify([agg, history]);
            if (el._historyPayload === payload) return;
            if (!el.contains(document.activeElement)) {
                var replacement = document.createElement('div');
                replacement.innerHTML = _opsHistoryHTML(agg, history, slug);
                var pane = el.closest('.ops-panel-pane');
                var paneScrollTop = pane ? pane.scrollTop : 0;
                var scroller = el.querySelector('.ops-history-scroll');
                var scrollLeft = scroller ? scroller.scrollLeft : 0;
                var x = window.scrollX, y = window.scrollY;
                el.replaceChildren.apply(el, Array.from(replacement.childNodes));
                scroller = el.querySelector('.ops-history-scroll');
                if (scroller) scroller.scrollLeft = scrollLeft;
                if (pane) pane.scrollTop = paneScrollTop;
                window.scrollTo(x, y);
                el._historyPayload = payload;
            }
            var latest = history[0] || {};
            el._historyNeedsPoll = ['pending', 'running', 'unconfirmed'].indexOf((latest.recovery || {}).state) !== -1;
            _opsRefreshOpenDiagDialog(slug, history);
        })
        .catch(function() {
            if (!isCurrent()) return;
            _opsHistoryFailed[slug] = true;
            el._historyNeedsPoll = true;
            _opsUpdateHealthStrip(slug, window._opsLatestStatus || {});
            if (!el._historyPayload && !el.contains(document.activeElement)) el.textContent = 'Run history is temporarily unavailable.';
        })
        .finally(function() {
            if (_opsHistoryInFlight[slug] === entry) delete _opsHistoryInFlight[slug];
        });
    return entry.promise;
}
function _opsRunKey(h, idx) {
    return String(h.id || h.created_at || h.started_at || idx);
}
function _opsParseRunDiagnostics(run) {
    var diagnostics = run.diagnostics || {};
    var recovery = run.recovery || {};
    var lines = [];
    var causes = {
        build_timeout: 'Overall build timeout', oom: 'Process ran out of memory',
        memory_allocation_failed: 'Memory allocation failed',
        process_termination_unconfirmed: 'Previous process termination is unconfirmed',
        publication_failed: 'Output publication failed', unknown_kill: 'Process killed; cause unknown',
        source_blocked: 'Data source unavailable', start_failed: 'Build could not start', cancelled: 'Build stopped'
    };
    if (diagnostics.cause) lines.push({ kind: 'cause', text: causes[diagnostics.cause] || String(diagnostics.cause).replace(/_/g, ' ') });
    else if (diagnostics.transient === true) lines.push({ kind: 'cause', text: 'Transient connection failure' });
    else if (['error', 'timeout', 'oom_killed'].indexOf(run.status) !== -1) lines.push({ kind: 'cause', text: 'Cause unknown' });
    if (diagnostics.stage) lines.push({ kind: 'meta', text: 'Last stage: ' + diagnostics.stage + (diagnostics.state ? ' (' + diagnostics.state + ')' : '') });
    var labels = {
        pending: 'Automatic retry pending', running: 'Automatic retry running',
        succeeded: 'Recovered automatically', exhausted: 'Automatic retries exhausted',
        cancelled: 'Automatic recovery cancelled', expired: 'Automatic recovery expired',
        superseded: 'Recovery superseded by a newer successful run',
        ineligible: 'Automatic replay unavailable', unconfirmed: 'Previous outcome unconfirmed; no automatic replay'
    };
    if (recovery.state) {
        var disposition = labels[recovery.state] || String(recovery.state).replace(/_/g, ' ');
        if (recovery.attempt != null) disposition += ' \u00b7 ' + recovery.attempt + ' of 2 retries used';
        lines.push({ kind: 'recovery', state: recovery.state, text: disposition });
        if (recovery.state === 'pending' && recovery.due_at) {
            var due = new Date(recovery.due_at);
            if (!isNaN(due.getTime())) lines.push({ kind: 'meta', text: 'Retry due: ' + due.toLocaleString() });
        }
        var reasons = {
            report_replay_not_safe: 'Report has no safe replay contract',
            publication_outcome_unconfirmed: 'Publication outcome is unconfirmed',
            operation_outcome_unconfirmed: 'Operation outcome is unconfirmed',
            permanent_or_unknown_failure: 'Failure is permanent or its cause is unknown',
            memory_failure: 'Memory failure requires investigation',
            active_run_deferred: 'Waiting for the active run to finish',
            recovery_age_exceeded: 'Four-hour recovery window reached',
            attempt_budget_exhausted: 'Two additional attempts used',
            report_unavailable_or_unsafe: 'Report is unavailable or no longer safe to replay'
        };
        if (recovery.reason) lines.push({ kind: 'reason', text: reasons[recovery.reason] || String(recovery.reason).replace(/_/g, ' ') });
    }
    var kv = [];
    var timings = [];
    var refs = [];
    var timeout = diagnostics.timeout_seconds != null ? diagnostics.timeout_seconds : diagnostics.effective_timeout_seconds;
    if (timeout != null) kv.push({ k: 'Build limit', v: timeout + ' seconds' });
    (diagnostics.errors || []).forEach(function(error) {
        kv.push({ k: 'Error', v: [error.class, error.code].filter(Boolean).join(' \u00b7 '), err: true });
    });
    if (diagnostics.attempt != null) kv.push({ k: 'Query attempt', v: String(diagnostics.attempt) });
    if (diagnostics.retry_count) kv.push({ k: 'Managed read retries', v: diagnostics.retry_count + (diagnostics.retry_count >= 255 ? '+' : '') });
    (diagnostics.retry_history || []).forEach(function(retry) {
        kv.push({ k: 'Retry after attempt ' + retry.attempt, v: retry.reason.replace(/_/g, ' ') + ' \u00b7 ' + retry.class });
    });
    (diagnostics.timings || []).forEach(function(timing) {
        timings.push({ k: String(timing.stage), v: timing.elapsed_ms + ' ms' });
    });
    if (diagnostics.source_type) refs.push({ k: 'Source type', v: String(diagnostics.source_type), copy: false });
    if (diagnostics.source_id) refs.push({ k: 'Source reference', v: String(diagnostics.source_id), copy: true });
    if (diagnostics.query_id) refs.push({ k: 'Query reference', v: String(diagnostics.query_id), copy: true });
    var evidenceCount = kv.length + timings.length + refs.length;
    var tone = recovery.state === 'succeeded' ? 'ok'
        : (recovery.state === 'pending' || recovery.state === 'running' || recovery.state === 'unconfirmed' || run.status === 'timeout' ? 'warn'
            : (_opsIsFailedStatus(run.status) ? 'error' : 'neutral'));
    return {
        lines: lines, kv: kv, timings: timings, refs: refs,
        evidenceCount: evidenceCount, tone: tone, recoveryState: recovery.state || '',
        hasAny: lines.length > 0 || evidenceCount > 0
    };
}
function _opsDispositionBadgeHTML(recovery) {
    var state = (recovery || {}).state;
    if (!state) return '';
    var map = {
        pending: ['warn', 'Pending'],
        running: ['info', 'Active'],
        exhausted: ['error', 'Exhausted'],
        unconfirmed: ['warn', 'Unconfirmed'],
        ineligible: ['neutral', 'Ineligible'],
        succeeded: ['ok', 'Recovered'],
        cancelled: ['neutral', 'Cancelled'],
        expired: ['neutral', 'Expired'],
        superseded: ['neutral', 'Superseded']
    };
    var item = map[state] || ['neutral', String(state).replace(/_/g, ' ')];
    var dot = state === 'running' ? '<span class="ops-disp-dot" aria-hidden="true"></span>' : '';
    return '<span class="ops-disp-badge ' + item[0] + '">' + dot + esc(item[1]) + '</span>';
}
function _opsHistoryHTML(agg, history, slug) {
    if (!history.length) return '<div class="ops-history-empty">No completed runs yet.</div>';
    var rateCls = '';
    if (agg.success_rate != null) {
        rateCls = agg.success_rate >= 0.9 ? 'ok' : (agg.success_rate < 0.5 ? 'error' : '');
    }
    var parsed = history.map(function(h) { return _opsParseRunDiagnostics(h); });
    var showActions = history.some(function(h, idx) { return !!h.id || parsed[idx].hasAny; });
    var html = '<div class="ops-summary ops-history-stats">';
    html += _opsStat(agg.runs != null ? agg.runs : '—', 'Runs (' + (agg.window_days || 90) + 'd)', '');
    html += _opsStat(_fmtPct(agg.success_rate), 'Success rate', rateCls);
    html += _opsStat(agg.avg_duration_s != null ? _fmtDuration(agg.avg_duration_s) : '—', 'Avg duration (successful)', '');
    html += _opsStat(agg.p95_duration_s != null ? _fmtDuration(agg.p95_duration_s) : '—', 'P95 duration (successful)', '');
    html += _opsStat(_fmtMB(agg.avg_peak_memory_mb), 'Avg peak mem', '');
    html += _opsStat(_fmtMB(agg.max_peak_memory_mb), 'Max observed mem', '');
    html += '</div>';
    html += '<div class="ops-history-scroll"><table class="ops-history-table"><thead><tr>'
        + '<th>Started</th><th>Trigger</th><th>Status</th><th>Queue wait</th><th>Duration</th><th>Peak mem</th>'
        + (showActions ? '<th class="ops-history-actions-col">Actions</th>' : '')
        + '</tr></thead><tbody>';
    history.forEach(function(h, idx) {
        var started = h.started_at || h.created_at;
        var diag = parsed[idx];
        var key = _opsRunKey(h, idx);
        var isInspected = _opsOpenDiag && _opsOpenDiag.slug === slug && _opsOpenDiag.key === key;
        var actionsHtml = '';
        if (showActions) {
            var btns = '';
            if (diag.hasAny) {
                var countBadge = diag.evidenceCount > 0 ? ' <span class="ops-diag-count">' + diag.evidenceCount + '</span>' : '';
                btns += '<button type="button" class="ops-history-btn ops-diag-btn" data-ops-diag-run="' + escAttr(key) + '" aria-haspopup="dialog" aria-expanded="' + (isInspected ? 'true' : 'false') + '">Diagnostics' + countBadge + '</button>';
            }
            if (h.id) {
                btns += '<button type="button" class="ops-history-btn ops-history-log-btn" data-ops-view-run="' + escAttr(h.id) + '">View log</button>';
            }
            actionsHtml = '<td class="ops-history-actions-cell"><div class="ops-history-actions-wrap">' + (btns || '\u2014') + '</div></td>';
        }
        html += '<tr data-run-created="' + escAttr(h.created_at || h.started_at || '') + '" data-run-key="' + escAttr(key) + '"' + (isInspected ? ' class="is-inspected"' : '') + '>'
            + '<td>' + (started ? _timeAgo(started) : '—') + '</td>'
            + '<td>' + esc(h.trigger || '') + '</td>'
            + '<td><span class="ops-history-status-wrap"><span class="ops-history-status ' + esc(h.status || '') + '">' + esc(_opsStatusLabel(h.status)) + '</span>' + _opsDispositionBadgeHTML(h.recovery) + '</span></td>'
            + '<td>' + (h.queue_wait_seconds != null ? _fmtDuration(h.queue_wait_seconds) : '—') + '</td>'
            + '<td>' + (h.duration_seconds != null ? _fmtDuration(h.duration_seconds) : '—') + '</td>'
            + '<td>' + _fmtMB(h.peak_memory_mb) + '</td>'
            + actionsHtml
            + '</tr>';
    });
    html += '</tbody></table></div>';
    return html;
}
function _opsEnsureDiagDialog() {
    var dialog = document.getElementById('opsDiagDialog');
    if (dialog) return dialog;
    dialog = document.createElement('dialog');
    dialog.id = 'opsDiagDialog';
    dialog.className = 'ui-dialog ops-diag-dialog';
    dialog.setAttribute('aria-labelledby', 'opsDiagTitle');
    dialog.addEventListener('click', function(e) {
        if (e.target === dialog) { dialog.close(); return; }
        var closeBtn = e.target.closest('[data-ops-diag-close]');
        if (closeBtn) { dialog.close(); return; }
        var copyBtn = e.target.closest('[data-ops-diag-copy]');
        if (copyBtn) {
            var val = copyBtn.dataset.opsDiagCopy || '';
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(val).then(function() {
                    copyBtn.textContent = 'Copied \u2713';
                    copyBtn.classList.add('copied');
                    setTimeout(function() { copyBtn.textContent = 'Copy'; copyBtn.classList.remove('copied'); }, 1500);
                }).catch(function() {});
            }
            return;
        }
        var logBtn = e.target.closest('[data-ops-diag-open-log]');
        if (logBtn && _opsOpenDiag) {
            var targetSlug = _opsOpenDiag.slug;
            var targetRunId = logBtn.dataset.opsDiagOpenLog;
            dialog.close();
            _opsSelectRunLog(targetSlug, targetRunId);
        }
    });
    dialog.addEventListener('focusout', function() {
        if (!dialog._pendingRefresh) return;
        setTimeout(function() {
            var pending = dialog._pendingRefresh;
            if (!pending || !dialog.open) return;
            var active = document.activeElement;
            if (!dialog.contains(active) || active === dialog || active.hasAttribute('data-ops-diag-close')) {
                dialog._pendingRefresh = null;
                _opsRefreshOpenDiagDialog(pending.slug, pending.history);
            }
        }, 0);
    });
    dialog.addEventListener('close', function() {
        var prev = _opsOpenDiag;
        _opsOpenDiag = null;
        dialog._pendingRefresh = null;
        document.querySelectorAll('.ops-diag-btn[aria-expanded="true"]').forEach(function(btn) {
            btn.setAttribute('aria-expanded', 'false');
        });
        document.querySelectorAll('.ops-history-table tr.is-inspected').forEach(function(tr) {
            tr.classList.remove('is-inspected');
        });
        if (prev) {
            var histEl = document.getElementById('opsHist_' + prev.slug);
            var target = (histEl && histEl.querySelector('[data-ops-diag-run="' + CSS.escape(prev.key) + '"]')) || prev.opener;
            if (target && target.isConnected) target.focus({ preventScroll: true });
        }
    });
    document.body.appendChild(dialog);
    return dialog;
}
function _opsDiagDialogInnerHTML(slug, run) {
    var r = reports.find(function(x) { return x.slug === slug; });
    var reportName = (r && r.name) || slug;
    var started = run.started_at || run.created_at;
    var diag = _opsParseRunDiagnostics(run);
    var kicker = [reportName, started ? _timeAgo(started) : '', run.trigger || ''].filter(Boolean).join(' \u00b7 ');
    var header = '<div class="ops-diag-header">'
        + '<div class="ops-diag-header-main">'
        + '<div class="ops-diag-kicker">' + esc(kicker) + '</div>'
        + '<div class="ops-diag-title-row">'
        + '<h2 id="opsDiagTitle" class="ops-diag-title">Run diagnostics</h2>'
        + '<span class="ops-diag-status-badge ' + esc(run.status || '') + '">' + esc(_opsStatusLabel(run.status)) + '</span>'
        + '</div></div>'
        + '<button type="button" class="ops-diag-close-btn" data-ops-diag-close aria-label="Close run diagnostics">&times;</button>'
        + '</div>';
    var body = '<div class="ops-diag-body">';
    if (diag.lines.length) {
        body += '<div class="ops-diag-callout ' + diag.tone + '">'
            + diag.lines.map(function(item) {
                return '<div class="ops-diag-line ops-diag-' + item.kind + '">' + esc(item.text) + '</div>';
            }).join('')
            + '</div>';
    }
    body += '<div class="ops-diag-metrics">'
        + '<div class="ops-diag-metric"><span class="ops-diag-metric-lbl">Queue</span><span class="ops-diag-metric-val">' + (run.queue_wait_seconds != null ? _fmtDuration(run.queue_wait_seconds) : '\u2014') + '</span></div>'
        + '<div class="ops-diag-metric"><span class="ops-diag-metric-lbl">Duration</span><span class="ops-diag-metric-val">' + (run.duration_seconds != null ? _fmtDuration(run.duration_seconds) : '\u2014') + '</span></div>'
        + '<div class="ops-diag-metric"><span class="ops-diag-metric-lbl">Peak mem</span><span class="ops-diag-metric-val">' + _fmtMB(run.peak_memory_mb) + '</span></div>'
        + '<div class="ops-diag-metric"><span class="ops-diag-metric-lbl">Limit</span><span class="ops-diag-metric-val">' + _fmtMB(run.memory_limit_mb) + '</span></div>'
        + '</div>';
    if (diag.kv.length) {
        body += '<div class="ops-diag-section"><div class="ops-diag-section-title">Diagnostic evidence</div><div class="ops-diag-kv-card">'
            + diag.kv.map(function(row) {
                return '<div class="ops-diag-kv-row"><span class="ops-diag-kv-k">' + esc(row.k + ': ') + '</span>'
                    + '<span class="ops-diag-kv-v' + (row.err ? ' is-err' : '') + '">' + esc(row.v) + '</span></div>';
            }).join('')
            + '</div></div>';
    }
    if (diag.timings.length) {
        body += '<div class="ops-diag-section"><div class="ops-diag-section-title">Stage timings</div><div class="ops-diag-kv-card">'
            + diag.timings.map(function(row) {
                return '<div class="ops-diag-kv-row"><span class="ops-diag-kv-k">' + esc(row.k + ': ') + '</span>'
                    + '<span class="ops-diag-kv-v">' + esc(row.v) + '</span></div>';
            }).join('')
            + '</div></div>';
    }
    if (diag.refs.length) {
        body += '<div class="ops-diag-section"><div class="ops-diag-section-title">Source &amp; query references</div>';
        diag.refs.forEach(function(ref) {
            if (!ref.copy) {
                body += '<div class="ops-diag-kv-card"><div class="ops-diag-kv-row"><span class="ops-diag-kv-k">' + esc(ref.k + ': ') + '</span><span class="ops-diag-kv-v">' + esc(ref.v) + '</span></div></div>';
            } else {
                body += '<div class="ops-diag-ref-item"><div class="ops-diag-ref-head">'
                    + '<span class="ops-diag-ref-label">' + esc(ref.k) + '</span>'
                    + '<button type="button" class="ops-diag-copy-btn" data-ops-diag-copy="' + escAttr(ref.v) + '">Copy</button>'
                    + '</div><div class="ops-diag-ref-code">' + esc(ref.v) + '</div></div>';
            }
        });
        body += '</div>';
    }
    if (diag.evidenceCount === 0) {
        body += '<div class="ops-diag-empty">No additional structured evidence was recorded for this run.</div>';
    }
    body += '</div>';
    var footerNote = (diag.recoveryState === 'pending' || diag.recoveryState === 'running')
        ? 'Updates automatically while open.'
        : (diag.recoveryState === 'unconfirmed'
            ? 'Unconfirmed outcomes are never replayed automatically.'
            : 'Read-only diagnostic snapshot.');
    var footer = '<div class="ops-diag-footer">'
        + '<span class="ops-diag-footer-note">' + esc(footerNote) + '</span>'
        + '<div class="ops-diag-footer-actions">'
        + (run.id ? '<button type="button" class="ops-history-btn ops-history-log-btn" data-ops-diag-open-log="' + escAttr(run.id) + '">View run log</button>' : '')
        + '<button type="button" class="ops-history-btn" data-ops-diag-close>Close</button>'
        + '</div></div>';
    return '<div class="ops-diag-shell">' + header + body + footer + '</div>';
}
function _opsOpenDiagDialog(slug, key, opener) {
    var history = _opsHistoryCache[slug] || [];
    var run = null;
    for (var i = 0; i < history.length; i++) {
        if (_opsRunKey(history[i], i) === key) { run = history[i]; break; }
    }
    if (!run) return;
    var dialog = _opsEnsureDiagDialog();
    dialog._pendingRefresh = null;
    _opsOpenDiag = { slug: slug, key: key, opener: opener || null, payload: JSON.stringify(run) };
    dialog.innerHTML = _opsDiagDialogInnerHTML(slug, run);
    document.querySelectorAll('.ops-diag-btn[aria-expanded="true"]').forEach(function(btn) {
        btn.setAttribute('aria-expanded', 'false');
    });
    document.querySelectorAll('.ops-history-table tr.is-inspected').forEach(function(tr) {
        tr.classList.remove('is-inspected');
    });
    if (opener) {
        opener.setAttribute('aria-expanded', 'true');
        var tr = opener.closest('tr');
        if (tr) tr.classList.add('is-inspected');
    }
    if (!dialog.open) dialog.showModal();
    var closeBtn = dialog.querySelector('.ops-diag-close-btn');
    if (closeBtn) closeBtn.focus({ preventScroll: true });
}
function _opsRefreshOpenDiagDialog(slug, history) {
    if (!_opsOpenDiag || _opsOpenDiag.slug !== slug) return;
    var dialog = document.getElementById('opsDiagDialog');
    if (!dialog || !dialog.open) return;
    var run = null;
    for (var i = 0; i < history.length; i++) {
        if (_opsRunKey(history[i], i) === _opsOpenDiag.key) { run = history[i]; break; }
    }
    if (!run) return;
    var nextPayload = JSON.stringify(run);
    if (nextPayload === _opsOpenDiag.payload) return;
    /* Defer replacement while the person is focused on a copy/action control inside the modal. */
    var active = document.activeElement;
    if (dialog.contains(active) && active !== dialog && !active.hasAttribute('data-ops-diag-close')) {
        dialog._pendingRefresh = { slug: slug, history: history };
        return;
    }
    dialog._pendingRefresh = null;
    var bodyEl = dialog.querySelector('.ops-diag-body');
    var scrollTop = bodyEl ? bodyEl.scrollTop : 0;
    var hadHeaderCloseFocus = active && active.classList.contains('ops-diag-close-btn');
    var hadFooterCloseFocus = active && !hadHeaderCloseFocus && active.hasAttribute('data-ops-diag-close');
    dialog.innerHTML = _opsDiagDialogInnerHTML(slug, run);
    _opsOpenDiag.payload = nextPayload;
    bodyEl = dialog.querySelector('.ops-diag-body');
    if (bodyEl) bodyEl.scrollTop = scrollTop;
    if (hadHeaderCloseFocus) {
        var newClose = dialog.querySelector('.ops-diag-close-btn');
        if (newClose) newClose.focus({ preventScroll: true });
    } else if (hadFooterCloseFocus) {
        var newFooterClose = dialog.querySelector('.ops-diag-footer [data-ops-diag-close]');
        if (newFooterClose) newFooterClose.focus({ preventScroll: true });
    }
}
function _opsStatusLabel(s) {
    if (s === 'success') return 'OK';
    if (s === 'oom_killed') return 'OOM killed';
    if (s === 'timeout') return 'Timed out';
    if (!s) return '?';
    return s.charAt(0).toUpperCase() + s.slice(1);
}
/* Immediately update a row's status + actions after an action */
function _opsRefreshAfterAction(slug, needsExpand) {
    _opsStatusRevision++;
    if (_opsSystemStatusController) _opsSystemStatusController.abort();
    _opsSystemStatusController = null;
    _opsSystemStatusRequest = null;
    if (needsExpand && !_opsExpandedSlugs[slug]) {
        _opsExpandInPlace(slug);
    }
    /* Use the serialized poll so an old status response cannot overwrite an action. */
    setTimeout(function() { _opsScheduleStatusPoll(0); }, 300);
}

function opsRun(slug, mode) {
    if ((window._opsRunPending || {})[slug]) return;
    var focusedSlug = _opsFocusedRowSlug();
    _opsStatusRevision++;
    _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
    delete _opsSelectedRunIds[slug];
    if (!window._opsRunPending) window._opsRunPending = {};
    window._opsRunPending[slug] = true;
    if (_opsSystemStatusController) _opsSystemStatusController.abort();
    _opsSystemStatusController = null;
    _opsSystemStatusRequest = null;
    /* Optimistic UI update — show running immediately */
    var tr = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"]');
    if (tr) {
        var tds = tr.querySelectorAll('td');
        if (tds.length >= 7) {
            tds[3].innerHTML = '<div class="ops-status running"><span class="ops-status-dot"></span><span class="ops-status-text">Starting...</span></div>'
                + _opsStatusDetailHTML('');
            var r = null;
            reports.forEach(function(rep) { if (rep.slug === slug) r = rep; });
            if (r) tds[7].innerHTML = _opsActionsCell(r, true, false);
        }
    }

    /* Kill old live poller if exists, reset terminal content */
    if (_opsLivePollers[slug]) {
        clearInterval(_opsLivePollers[slug]);
        delete _opsLivePollers[slug];
    }
    var termBody = document.getElementById('opsTermBody_' + slug);
    if (termBody) {
        _opsSwitchTab(slug, 'terminal');
        _opsSetTerminalState(slug, 'Starting', false, '(starting...)');
        _opsUpdateHealthStrip(slug, window._opsLatestStatus || {});
    }
    _opsApplyFilterToRows(window._opsLatestStatus || {}, focusedSlug);

    boundedFetch(apiUrl('/api/reports/' + encodeURIComponent(slug) + '/run'), {
        method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({cache:mode||'normal', cache_mode:mode||'normal'})
    }).then(function(resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
    }).then(function(data) {
        if (!data || !data.ok) throw new Error((data && (data.message || data.error)) || 'Run request was not accepted');
        delete window._opsRunPending[slug];
        _opsRefreshAfterAction(slug, true);
    }).catch(function(error) {
        delete window._opsRunPending[slug];
        _opsSetTerminalState(slug, 'Run request unconfirmed', false,
            'The run request could not be confirmed: ' + (error.message || 'network error'));
        _opsUpdateHealthStrip(slug, window._opsLatestStatus || {});
        showToast('Run request could not be confirmed: ' + (error.message || 'network error'), 'error');
        _opsRefreshAfterAction(slug, false);
    });
}
function opsResumeRefresh(slug) {
    studioFetch('/api/reports/' + encodeURIComponent(slug) + '/resume_refresh', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
    }).then(function(resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
    }).then(function(data) {
        if (!data || !data.ok) throw new Error((data && (data.message || data.error)) || 'Resume was not accepted');
        var r = reports.find(function(x) { return x.slug === slug; });
        if (r) r.refresh_suspended_at = null;
        showToast('Auto-refresh resumed' + (r ? ' for ' + r.name : ''), 'success');
        _opsRefreshAfterAction(slug, true);
        renderOperations();
    }).catch(function(error) {
        showToast('Could not resume auto-refresh: ' + (error.message || 'network error'), 'error');
    });
}
var _opsStopsPending = new Map();
function opsStop(slug) {
    if (_opsStopsPending.has(slug)) return;
    var request = new AbortController();
    _opsStopsPending.set(slug, request);
    var label = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"] .ops-status-text');
    if (label) label.textContent = 'Stopping...';
    _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
    _opsAbortHistory(slug);
    /* Keep the active row until status confirms the stop. An idle response
       must still reconcile the expanded terminal, history and live poller. */
    _opsRefreshAfterAction(slug, false);
    boundedFetch(apiUrl('/api/reports/' + encodeURIComponent(slug) + '/stop'), {method:'POST', signal:request.signal}).then(function(resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
    }).then(function(data) {
        if (!data || data.stopped !== true) throw new Error(data && data.error || 'Stop was not accepted');
    }).catch(function(error) {
        if (_opsStopsPending.get(slug) !== request) return;
        showToast('Stop request could not be confirmed: ' + (error.message || 'network error'), 'error');
    }).finally(function() {
        if (_opsStopsPending.get(slug) !== request) return;
        _opsStopsPending.delete(slug);
        _opsRefreshAfterAction(slug, false);
    });
}
function opsToggleExpand(slug) {
    _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
    _opsAbortHistory(slug);
    if (_opsExpandedSlugs[slug]) {
        _opsCollapseInPlace(slug);
    } else {
        _opsExpandInPlace(slug);
    }
}
function _opsDoAction(action, trigger) {
    /* Server log toggle — no API call, no re-render */
    if (action === 'server-log') {
        var drawer = document.getElementById('serverLogDrawer');
        if (drawer.classList.contains('open')) {
            closeServerLog();
        } else {
            setDrawerOpen('serverLogDrawer', 'serverLogOverlay', true, trigger);
            opsRefreshServerLog();
        }
        return;
    }

    if (_opsSystemActions[action]) return;
    _opsSystemActions[action] = true;
    renderOperations();
    var url, body = {};
    switch (action) {
        case 'run-all': url='/api/system/run-all'; break;
        case 'run-all-fresh': url='/api/system/run-all'; body={cache:'fresh', cache_mode:'fresh'}; break;
        case 'run-all-cached': url='/api/system/run-all'; body={cache:'force', cache_mode:'force'}; break;
        case 'stop-all': url='/api/system/stop-all'; break;
        case 'clear-cache': url='/api/system/cache/clear'; break;
        case 'refresh': url='/api/system/registry/refresh'; break;
        case 'git-sync': url='/api/system/git/sync'; break;
    }
    var headers = {'Content-Type':'application/json'};
    if (action === 'refresh') headers['Idempotency-Key'] = _opsNewKey();
    studioFetch(url, {method:'POST', headers:headers, body:JSON.stringify(body)})
        .then(function(r) { return r.json().then(function(data) { return {status: r.status, data: data}; }); })
        .then(function(res) {
            var data = res.data;
            if (res.status === 202 && data.status_url && data.operation_id) {
                /* Accepted, NOT done: keep the action busy and poll its status.
                   A duplicate is the action the server already holds. If no
                   worker has claimed it for longer than the usual wait, say so
                   at once instead of starting that wait over. */
                var heldFor = data.duplicate && data.state === 'accepted' ? (Number(data.age_seconds) || 0) * 1000 : 0;
                _opsActionStatusLabel = data.state === 'running' ? 'Running\u2026' : 'Scheduled\u2026';
                if (heldFor < _OPS_TRACK_PATIENCE_MS) showToast(data.message || 'Registry refresh scheduled', 'info');
                _opsTrackAction(action, data.status_url, heldFor);
                renderOperations();
                return;
            }
            _opsSystemActions[action] = false;
            if (action === 'git-sync') window._gitSyncChecked = false;  /* re-read the repository card */
            if (data.ok) {
                showToast(data.message || action.replace(/-/g,' ') + ' done', 'success');
            } else {
                var errMsg = data.message || data.error || action.replace(/-/g,' ') + ' failed';
                showToast(errMsg, 'error');
                addError('system', action.replace(/-/g,' '), errMsg);
            }
            renderOperations();
        }).catch(function(e) {
            _opsSystemActions[action] = false;
            /* The POST is never replayed. For the durable action the outcome of
               a failed request is unknown, so say so instead of "failed". */
            var errMsg = action === 'refresh'
                ? 'Registry refresh not confirmed \u2014 check Operations before trying again.'
                : 'System action failed: ' + (e.message || action);
            showToast(errMsg, 'error');
            addError('system', action.replace(/-/g,' '), errMsg);
            renderOperations();
        });
}

/* ── Durable system action tracking (202 + status URL) ──
   One request in flight, a generation guard against stale responses, paused
   while the tab is hidden or the page is unmounted, never re-POSTs. */
var _opsActionStatusLabel = '';
var _opsTracked = null;   /* {action, url, gen, timer, ctrl, inFlight, failures, polls, since, patient, hold} */
var _opsTrackGen = 0;
var _OPS_TRACK_KEY = 'trellum.opsAction';
/* An action no worker has claimed after this long is reported once and the
   button handed back. The server keeps it and runs it when a current worker
   appears, so it is then watched slowly and quietly: a late result still shows.
   The server gives up on it after a few minutes and reports that as a failed
   refresh with its own message (see maintenance_actions.ACCEPTED_TTL).
   Asking again meanwhile returns the same action; when that action is already
   older than this, the button stays busy ("Waiting for a worker") until the
   server settles it rather than starting another wait. */
var _OPS_TRACK_PATIENCE_MS = 60000;
var _OPS_TRACK_LATE_MS = 15000;
function _opsRefreshLabel() {
    return _opsSystemActions.refresh && _opsActionStatusLabel ? _opsActionStatusLabel : '&#8635; Reload Registry';
}
function _opsNewKey() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return 'k' + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
}
function _opsSetActionLabel(text) {
    _opsActionStatusLabel = text;
    var btn = document.querySelector('[data-ops-action="refresh"]');
    if (btn) btn.textContent = text;
}
function _opsTrackAction(action, url, waitedMs) {
    _opsStopTracking();
    waitedMs = waitedMs || 0;
    _opsTracked = {action: action, url: url, gen: ++_opsTrackGen, timer: null, ctrl: null, inFlight: false, failures: 0, polls: 0, since: Date.now() - waitedMs, patient: false, hold: false};
    if (waitedMs >= _OPS_TRACK_PATIENCE_MS) { _opsStopWaiting(_opsTracked, true); return; }
    try { sessionStorage.setItem(_OPS_TRACK_KEY, JSON.stringify({action: action, url: url})); } catch (e) {}
    _opsScheduleTrack(800);
}
function _opsStopTracking() {
    if (!_opsTracked) return;
    _opsTrackGen++;
    clearTimeout(_opsTracked.timer);
    if (_opsTracked.ctrl) _opsTracked.ctrl.abort();
    _opsTracked = null;
}
function _opsScheduleTrack(delay) {
    var t = _opsTracked;
    if (!t) return;
    clearTimeout(t.timer);
    if (document.hidden || !_opsPageActive) return;   /* resumed by visibility/pageshow */
    t.timer = setTimeout(function() { t.timer = null; _opsPollTracked(t.gen); }, delay);
}
function _opsPollTracked(gen) {
    var t = _opsTracked;
    if (!t || t.gen !== gen || t.inFlight) return;
    if (document.hidden || !_opsPageActive) return;
    if (viewMode !== 'ops') {
        /* Unmounted: stop polling; the saved id resumes when Operations returns. */
        var a = t.action;
        _opsStopTracking();
        _opsSystemActions[a] = false;
        _opsActionStatusLabel = '';
        return;
    }
    t.inFlight = true;
    t.polls++;
    t.ctrl = new AbortController();
    var timer = setTimeout(function() { t.ctrl.abort(); }, 8000);
    apiFetch(t.url, {cache: 'no-store', signal: t.ctrl.signal})
        .then(function(r) {
            if (r.status === 404 || r.status === 403) { var e = new Error('gone'); e.terminal = true; throw e; }
            return r.json();
        })
        .then(function(data) {
            clearTimeout(timer);
            if (!_opsTracked || _opsTracked.gen !== gen) return;   /* stale */
            t.inFlight = false;
            t.failures = 0;
            if (data.terminal) { _opsFinishTracked(data); return; }
            if (t.patient) {
                if (t.hold) _opsSetActionLabel(data.state === 'running' ? 'Running\u2026' : 'Waiting for a worker\u2026');
                _opsScheduleTrack(_OPS_TRACK_LATE_MS);
                return;
            }
            if (data.state === 'accepted' && Date.now() - t.since >= _OPS_TRACK_PATIENCE_MS) { _opsStopWaiting(t); return; }
            _opsSetActionLabel(data.state === 'running' ? 'Running\u2026' : 'Scheduled\u2026');
            _opsScheduleTrack(t.polls < 5 ? 1000 : 3000);
        })
        .catch(function(e) {
            clearTimeout(timer);
            if (!_opsTracked || _opsTracked.gen !== gen) return;
            t.inFlight = false;
            t.failures++;
            if (t.patient) {
                /* The late watch fails quietly: the user was already told. A
                   busy button is handed back, though, with the usual message. */
                if ((e && e.terminal) || t.failures >= 5) {
                    if (t.hold) _opsFinishTracked({state: 'unconfirmed', terminal: true, message: 'Status could not be confirmed \u2014 check Operations before trying again.'});
                    else _opsStopTracking();
                } else _opsScheduleTrack(_OPS_TRACK_LATE_MS);
                return;
            }
            if ((e && e.terminal) || t.failures >= 5) {
                _opsFinishTracked({state: 'unconfirmed', terminal: true, message: 'Status could not be confirmed \u2014 check Operations before trying again.'});
                return;
            }
            _opsScheduleTrack(Math.min(1000 * Math.pow(2, t.failures), 8000));
        });
}
/* Nobody has claimed the action (for instance a worker still on an older
   version). Say so once, enable the button again, and keep watching slowly.
   The saved id is dropped so coming back to the page does not disable the
   button for another wait. With hold (a repeated request for an action that
   has already waited this long) the button stays busy instead, until the
   server reports the action's outcome. */
function _opsStopWaiting(t, hold) {
    t.patient = true;
    t.hold = !!hold;
    try { sessionStorage.removeItem(_OPS_TRACK_KEY); } catch (e) {}
    _opsSystemActions[t.action] = t.hold;
    _opsActionStatusLabel = t.hold ? 'Waiting for a worker\u2026' : '';
    showToast('Still waiting for a worker. Check that every worker runs this version.', 'warning', 10000);
    renderOperations();
    _opsScheduleTrack(_OPS_TRACK_LATE_MS);
}
function _opsFinishTracked(data) {
    var action = _opsTracked ? _opsTracked.action : 'refresh';
    _opsStopTracking();
    try { sessionStorage.removeItem(_OPS_TRACK_KEY); } catch (e) {}
    _opsSystemActions[action] = false;
    _opsActionStatusLabel = '';
    if (data.state === 'succeeded') {
        var msg = (data.message || 'Registry refreshed') + (typeof data.reports === 'number' ? ' (' + data.reports + ' reports)' : '');
        showToast(msg, 'success');
        if (data.warning) showToast(data.warning, 'warning');
    } else {
        var errMsg = data.message || 'Registry refresh failed';
        showToast(errMsg, 'error');
        addError('system', action.replace(/-/g,' '), errMsg);
    }
    renderOperations();   /* re-reads /api/registry once for the active page */
}
function _opsResumeTracking() {
    if (_opsTracked) {
        if (!_opsTracked.timer && !_opsTracked.inFlight) _opsScheduleTrack(200);
        return;
    }
    var saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(_OPS_TRACK_KEY) || 'null'); } catch (e) {}
    if (!saved || !saved.url || _opsSystemActions[saved.action]) return;
    _opsSystemActions[saved.action] = true;
    _opsActionStatusLabel = 'Scheduled\u2026';
    _opsTrackAction(saved.action, saved.url);
}
document.addEventListener('visibilitychange', function() {
    if (document.hidden) {
        Object.keys(_opsHistoryInFlight).forEach(_opsAbortHistory);
        if (_opsTracked) { clearTimeout(_opsTracked.timer); if (_opsTracked.ctrl) _opsTracked.ctrl.abort(); _opsTracked.inFlight = false; }
    } else {
        _opsResumeTracking();
    }
});
function _opsStartLivePollers(status) {
    Object.keys(_opsExpandedSlugs).forEach(function(slug) {
        if ((status.running || {})[slug] && !_opsSelectedRunIds[slug]) _opsStartLivePoll(slug);
    });
}
function _opsStartLivePoll(slug) {
    if (_opsLivePollers[slug]) return;
    _opsFetchLive(slug);
    _opsLivePollers[slug] = setInterval(function() { _opsFetchLive(slug); }, 2000);
}
function _opsFetchLive(slug) {
    var requestId = (_opsLiveRequests[slug] || 0) + 1;
    _opsLiveRequests[slug] = requestId;
    boundedFetch(apiUrl('/api/operations/reports/' + encodeURIComponent(slug) + '/log?mode=live'), { cache: 'no-store' })
        .then(function(r) { return r.json(); }).then(function(data) {
            if (_opsLiveRequests[slug] !== requestId || !_opsExpandedSlugs[slug] || _opsSelectedRunIds[slug]) return;
            var el = document.getElementById('opsTermBody_' + slug);
            if (!el) return;
            var shown = TrellumOperations.logText(data);
            if (shown.unavailable) {
                /* Unavailable is not quiet and not finished: say so, keep polling. */
                if (el.textContent === 'Loading...' || el.dataset.unavailable) { el.textContent = shown.text; el.dataset.unavailable = '1'; }
                return;
            }
            if (el.dataset.unavailable) { delete el.dataset.unavailable; el.textContent = 'Loading...'; }
            /* Empty live output cannot distinguish queued, quiet or completed runs. */
            var text = shown.quiet ? '' : shown.text;
            if (!text || !text.trim()) return;
            var wasAtBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < 50;
            el.innerHTML = _opsColorize(text);
            if (wasAtBottom) el.scrollTop = el.scrollHeight;
        }).catch(function() {
            if (_opsLiveRequests[slug] !== requestId || !_opsExpandedSlugs[slug] || _opsSelectedRunIds[slug]) return;
            var el = document.getElementById('opsTermBody_' + slug);
            if (el && el.textContent === 'Loading...') el.textContent = '(waiting for output...)';
        });
}
function _opsLoadLog(slug, runId) {
    var requestId = (_opsLiveRequests[slug] || 0) + 1;
    _opsLiveRequests[slug] = requestId;
    var url = '/api/operations/reports/' + encodeURIComponent(slug) + '/log?mode=last'
        + (runId ? '&run=' + encodeURIComponent(runId) : '');
    if (runId) {
        var bodyEl = document.getElementById('opsTermBody_' + slug);
        if (bodyEl) bodyEl.textContent = 'Loading...';
    }
    boundedFetch(apiUrl(url), { cache: 'no-store' })
        .then(function(r) { return r.json().then(function(d) { d._http = r.status; return d; }); }).then(function(data) {
            if (_opsLiveRequests[slug] !== requestId || !_opsExpandedSlugs[slug]) return;
            var el = document.getElementById('opsTermBody_' + slug);
            if (!el) return;
            if (data._http === 404) { el.textContent = 'No log available. Run the report to generate output.'; return; }
            var run = data.run || {};
            var failed = _opsIsFailedStatus(run.status);
            var heading = runId ? (failed ? 'Failed run' : 'Run log') : (failed ? 'Failed' : 'Last run');
            _opsSetTerminalState(slug, heading, failed, null);
            var shown = TrellumOperations.logText(data);
            if (shown.quiet) shown = { text: 'Status: ' + (run.status || 'unknown') + ' (exit ' + (run.exit_code == null ? '?' : run.exit_code) + ')' };
            el.innerHTML = shown.unavailable ? esc(shown.text) : _opsColorize(shown.text);
        }).catch(function() {
            if (_opsLiveRequests[slug] !== requestId || !_opsExpandedSlugs[slug]) return;
            var el = document.getElementById('opsTermBody_' + slug);
            if (el) el.textContent = 'No log available.';
        });
}
function _opsColorize(text) {
    return esc(text)
        .replace(/(\[\d{2}:\d{2}:\d{2}\])/g, '<span class="t-time">$1</span>')
        .replace(/(CACHE HIT [a-f0-9]+)/g, '<span class="t-cache">$1</span>')
        .replace(/(CACHE MISS [a-f0-9]+)/g, '<span class="t-warn">$1</span>')
        .replace(/(Done in [\d.]+s.*)/g, '<span class="t-done">$1</span>')
        .replace(/(ERROR|Error|FAIL|Traceback)/g, '<span class="t-err">$1</span>')
        .replace(/(\[PASS\])/g, '<span class="t-ok">$1</span>');
}
/* Server-log drawer close: the X, an overlay click, or Esc (see the
   keydown handler above) all funnel through here. */
function closeServerLog() {
    setDrawerOpen('serverLogDrawer', 'serverLogOverlay', false);
}
document.addEventListener('click', function(e) {
    if (e.target.closest('#opsServerLogRefresh')) opsRefreshServerLog();
    if (e.target.closest('#opsServerLogCopy')) opsCopyServerLog();
});
function opsRefreshServerLog() {
    studioFetch('/api/system/log?lines=500').then(function(r) { return r.json(); }).then(function(data) {
        var el = document.getElementById('opsServerLogBody');
        if (!el) return;
        el.innerHTML = _opsColorize(data.log || '(empty)');
        el.scrollTop = el.scrollHeight;
    });
}
function opsCopyServerLog() {
    var el = document.getElementById('opsServerLogBody');
    if (el) navigator.clipboard.writeText(el.textContent).then(function() { showToast('Build activity copied', 'success'); });
}

function _timeAgo(iso) {
    var d = (new Date() - new Date(iso)) / 1000;
    if (d < 60) return Math.round(d) + 's ago';
    if (d < 3600) return Math.round(d/60) + 'm ago';
    if (d < 86400) return Math.round(d/3600) + 'h ago';
    return Math.round(d/86400) + 'd ago';
}
function _fmtDuration(s) {
    if (s < 60) return Math.round(s) + 's';
    if (s < 3600) return Math.floor(s/60) + 'm ' + Math.round(s%60) + 's';
    return Math.floor(s/3600) + 'h ' + Math.floor((s%3600)/60) + 'm';
}
function _fmtMB(mb) {
    if (mb == null) return '—';
    if (mb >= 1024) return (mb / 1024).toFixed(1) + ' GB';
    return Math.round(mb) + ' MB';
}
function _fmtPct(x) {
    return x == null ? '—' : Math.round(x * 100) + '%';
}

/* ── Data Sources section ── */
/* Rows come with /api/system/status (source_states), so the section renders
   with the rest of the tab; _dsExpanded survives render() calls, and
   _dsTouched records that the person chose, so attention no longer forces
   the section open once they have collapsed it. */
var _dsExpanded = false;
var _dsTouched = false;
var _dsSources = [];
var _dsSearch = '';
var _dsSearchTimer = null;
var _dsServerSearch = false;   /* more sources than one read returns */
var _dsTotal = 0;
var _DS_ATTENTION = ['needs_credentials', 'needs_upload', 'failing'];
/* Same badge mapping as the settings page: [class, label]. */
var _DS_BADGES = {
    needs_credentials: ['ds-fail', 'Needs credentials'],
    needs_upload: ['ds-warn', 'Needs upload'],
    checking: ['ds-warn', 'Checking…'],
    connected: ['ds-ok', 'Connected'],
    failing: ['ds-fail', 'Failing'],
    not_in_repo: ['ds-warn', 'Not in repository'],
    unknown: ['ds-fail', 'Not declared']
};

function _dsSectionHTML(attention) {
    var html = '<div class="ds-section" id="dsSection">';
    html += '<div class="ds-header" data-ds-toggle>';
    html += '<span class="ds-header-title">Data Sources</span>';
    if (attention) html += '<span class="ds-header-count">' + attention + ' need' + (attention === 1 ? 's' : '') + ' attention</span>';
    html += '<span class="ds-header-toggle" id="dsToggle">' + (_dsExpanded ? '&#9660;' : '&#9654;') + '</span>';
    html += '</div>';
    html += '<div class="ds-body" id="dsBody" style="display:' + (_dsExpanded ? 'block' : 'none') + '"></div></div>';
    return html;
}

function toggleDsSection() {
    _dsExpanded = !_dsExpanded;
    _dsTouched = true;
    var body = document.getElementById('dsBody');
    var toggle = document.getElementById('dsToggle');
    if (!body || !toggle) return;
    body.style.display = _dsExpanded ? 'block' : 'none';
    toggle.innerHTML = _dsExpanded ? '&#9660;' : '&#9654;';
    if (_dsExpanded) renderDsTable();
}

/* Post-render hook: renderOperations() rebuilt the DOM with an empty body. */
function _restoreDsState() {
    if (_dsExpanded) renderDsTable();
}

function renderDsTable() {
    var body = document.getElementById('dsBody');
    if (!body) return;
    var sources = _dsSources;

    if (sources.length === 0 && !_dsSearch) {
        body.innerHTML = '<div class="ds-empty">No data sources declared. Add them to <code>data-sources/config.yaml</code> in your repository and publish.</div>';
        return;
    }

    /* Filter by search */
    var filtered = sources;
    if (_dsSearch) {
        var q = _dsSearch.toLowerCase();
        filtered = sources.filter(function(s) {
            return (s.name || '').toLowerCase().indexOf(q) >= 0
                || (s.type || '').toLowerCase().indexOf(q) >= 0;
        });
    }

    var html = '<input class="ds-search" type="text" placeholder="Search data sources…" value="' + esc(_dsSearch) + '" id="dsSearchInput">';
    html += '<table class="ds-table"><thead><tr><th>Name</th><th>Type</th><th>Status</th><th>Used By</th><th>Actions</th></tr></thead><tbody>';
    filtered.forEach(function(s) {
        var badge = _DS_BADGES[s.state] || ['ds-warn', s.state];
        var needs = s.state === 'needs_credentials' || s.state === 'needs_upload';
        html += '<tr>';
        html += '<td><div class="ds-name">' + esc(s.name) + '</div></td>';
        html += '<td><span class="ds-type-badge">' + esc(s.type || '—') + '</span></td>';
        html += '<td><span class="ds-status ' + badge[0] + '">' + esc(badge[1]) + '</span>'
            + (s.detail && s.state !== 'connected' ? '<div class="ds-desc">' + esc(s.detail.substring(0, 80)) + '</div>' : '') + '</td>';
        html += '<td>' + (s.blocks && s.blocks.length
            ? 'blocks ' + s.blocks.map(function(slug) { return '<code>' + esc(slug) + '</code>'; }).join(', ')
                + (s.blocks_total > s.blocks.length ? ' +' + (s.blocks_total - s.blocks.length) : '')
            : 'used by ' + (s.used_by_total || 0)) + '</td>';
        html += '<td><div class="ds-actions">';
        if (needs && opsHasRole('admin')) {
            html += '<a class="ds-action-btn" data-console-nav href="' + apiUrl('/settings/datasources?configure=' + encodeURIComponent(s.name)) + '#configure">Configure</a>';
        }
        if (s.upload && opsHasRole('developer', 'admin') && s.binding_scope !== 'org') {
            html += '<label class="ds-action-btn" title="Upload new version">'
                + '<input class="ds-upload-input" type="file" data-ds-upload="' + escAttr(s.name) + '">'
                + '↑ Upload</label>';
        }
        if (s.file && opsHasRole('developer', 'admin')) {
            html += '<button type="button" class="ds-action-btn" data-ds-download="' + escAttr(s.name) + '" title="Download">↓ Download</button>';
        }
        html += '</div></td>';
        html += '</tr>';
    });
    html += '</tbody></table>';
    if (_dsServerSearch && _dsTotal > sources.length) {
        html += '<div class="ds-desc" style="padding:8px 0">Showing the first ' + sources.length + ' of ' + _dsTotal + ' data sources. Search to narrow the list.</div>';
    }
    var hadFocus = document.activeElement && document.activeElement.id === 'dsSearchInput';
    body.innerHTML = html;

    /* Bind search: instant over the loaded sources; only a list longer than
       one read goes back to the server, after a typing pause. */
    var si = document.getElementById('dsSearchInput');
    if (hadFocus && si) { si.focus(); si.setSelectionRange(si.value.length, si.value.length); }
    if (si) si.addEventListener('input', function() {
        _dsSearch = this.value;
        clearTimeout(_dsSearchTimer);
        if (!_dsServerSearch) { renderDsTable(); return; }
        _dsSearchTimer = setTimeout(function() {
            _opsFetchSources().then(renderDsTable).catch(function() {});
        }, 400);
    });
}

function dsSendUpload(name, input) {
    if (!input.files || !input.files.length) return;
    var file = input.files[0];
    var fd = new FormData();
    fd.append('file', file);
    studioFetch('/api/datasources/' + encodeURIComponent(name) + '/upload', {
        method: 'POST', body: fd
    }).then(function(r) { return r.json(); }).then(function(data) {
        if (data.ok) {
            showToast('Uploaded ' + data.filename + ' (' + data.size + ' bytes)', 'success');
            renderOperations();
        } else {
            showToast('Upload failed: ' + (data.error || 'Unknown error'), 'error');
        }
    }).catch(function(err) {
        showToast('Upload failed: ' + err, 'error');
    });
    input.value = '';
}

function dsDownload(name) {
    studioFetch('/api/datasources/' + encodeURIComponent(name) + '/download')
        .then(function(r) {
            if (!r.ok) {
                return r.json().then(function(d) { throw new Error(d.error || r.statusText); });
            }
            var cd = r.headers.get('Content-Disposition') || '';
            var m = cd.match(/filename="?([^"]+)"?/);
            var filename = m ? m[1] : name;
            return r.blob().then(function(blob) { return { blob: blob, filename: filename }; });
        })
        .then(function(result) {
            var url = URL.createObjectURL(result.blob);
            var a = document.createElement('a');
            a.href = url;
            a.download = result.filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        })
        .catch(function(err) { showToast('Download failed: ' + err, 'error'); });
}

/* Auto-refresh Operations without overlapping requests or replacing the table. */
function _opsApplyStatus(status, revision, cycle) {
    var isCurrent = function() {
        return _opsPageActive && revision === _opsStatusRevision
            && cycle === _opsStatusCycle && viewMode === 'ops';
    };
    if (!isCurrent()) return Promise.resolve();
    var focusedSlug = _opsFocusedRowSlug();
    window._opsLatestStatus = status;
    var running = status.running || {};
    var queue = status.queue || [];
    var queueSlugs = queue.map(function(q) { return q.slug || q; });

    var historyRefresh = Promise.all(Object.keys(_opsExpandedSlugs).map(function(slug) {
        var el = document.getElementById('opsHist_' + slug);
        var row = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"]');
        var wasActive = row && row.querySelector('.ops-status.running, .ops-status.queued, .ops-status.finishing');
        if (running[slug] || queueSlugs.indexOf(slug) !== -1 || wasActive || (el && el._historyNeedsPoll)) return _opsLoadHistory(slug);
    }));

    /* Update summary stat values in-place */
    var stats = document.querySelectorAll('#content > .ops-summary > .ops-stat > .ops-stat-value');
    if (stats.length >= 7) {
        stats[1].textContent = Object.keys(running).length;
        stats[2].textContent = queue.length;
        if (status.server_uptime_seconds) stats[stats.length - 1].textContent = _fmtDuration(status.server_uptime_seconds);
    }

    /* Pull the registry outcome for rows that just left running or queued. */
    var transitioned = [];

    /* Update each row's status + actions in-place. */
    document.querySelectorAll('[data-ops-row]').forEach(function(tr) {
            var slug = tr.dataset.opsRow;
            var tds = tr.querySelectorAll('td');
            if (tds.length < 7) return;
            var statusTd = tds[3];
            var actionsTd = tds[7];

            var r = null;
            reports.forEach(function(rep) { if (rep.slug === slug) r = rep; });

            var isRunning = !!running[slug];
            var isQueued = queueSlugs.indexOf(slug) >= 0;
            var wasRunning = !!tr.querySelector('.ops-status.running');
            var wasQueued = !!tr.querySelector('.ops-status.queued');
            var wasFinishing = !!tr.querySelector('.ops-status.finishing');

            if ((window._opsRunPending || {})[slug]) return;
            if (!isRunning && !isQueued && _opsStopsPending.has(slug)) {
                // A later build can start after this one settles, even if
                // the server's acknowledgement of Stop never comes back.
                var settledStop = _opsStopsPending.get(slug);
                _opsStopsPending.delete(slug);
                settledStop.abort();
            }
            if (r) {
                r._statusRev = revision;
                if (isRunning || isQueued) r.build_status = isRunning ? 'running' : 'queued';
            }

            /* Update status cell */
            if (isRunning) {
                if (_opsExpandedSlugs[slug] && !_opsSelectedRunIds[slug]) {
                    if (!wasRunning && !wasQueued) {
                        _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
                        _opsSetTerminalState(slug, 'Starting', false, '(waiting for output...)');
                    }
                    _opsSetTerminalState(slug, 'Running', false, null);
                    _opsStartLivePoll(slug);
                }
                if (_opsExpandedSlugs[slug]) _opsUpdateHealthStrip(slug, status);
                var el = Math.round(running[slug].elapsed_seconds || 0);
                statusTd.innerHTML = '<div class="ops-status running"><span class="ops-status-dot"></span><span class="ops-status-text">' + (_opsStopsPending.has(slug) ? 'Stopping...' : 'Running') + '</span></div>'
                    + _opsStatusDetailHTML(el + 's elapsed');
            } else if (isQueued) {
                if (_opsExpandedSlugs[slug] && !_opsSelectedRunIds[slug]) {
                    if (_opsLivePollers[slug]) { clearInterval(_opsLivePollers[slug]); delete _opsLivePollers[slug]; }
                    _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
                    _opsSetTerminalState(slug, 'Queued', false, '(queued...)');
                }
                if (_opsExpandedSlugs[slug]) _opsUpdateHealthStrip(slug, status);
                statusTd.innerHTML = '<div class="ops-status queued"><span class="ops-status-dot"></span><span class="ops-status-text">' + (_opsStopsPending.has(slug) ? 'Stopping...' : 'Queued') + '</span></div>'
                    + _opsStatusDetailHTML('');
            } else if (wasRunning || wasQueued || wasFinishing) {
                /* Just finished — defer until we get the real outcome from
                   the registry refresh below. Show a transient "Finishing…"
                   so the user sees something happening and we don't lie. */
                if (r) r.build_status = 'finishing';
                statusTd.innerHTML = '<div class="ops-status finishing"><span class="ops-status-dot"></span><span class="ops-status-text">Finishing…</span></div>'
                    + _opsStatusDetailHTML('');
                transitioned.push(slug);
            }

            /* The optimistic Starting row already looks active to status polling.
               Replace just its button once the request is settled and the run is active. */
            var starting = (isRunning || isQueued) && actionsTd && actionsTd.querySelector('[data-ops-starting]');
            if (starting && r && !r.native && opsHasRole('developer', 'admin')) {
                starting.outerHTML = _opsStopButton(slug);
            } else if ((isRunning || isQueued) !== (wasRunning || wasQueued)) {
                if (r && actionsTd) _opsRefreshActions(actionsTd, r, isRunning, isQueued);
            }
    });

    if (transitioned.length) {
            transitioned.forEach(function(slug) {
                if (_opsLivePollers[slug]) { clearInterval(_opsLivePollers[slug]); delete _opsLivePollers[slug]; }
                _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
            });
            return Promise.all([historyRefresh, _opsFetchCatalog()
                .then(function() {
                    if (!isCurrent()) return;
                    transitioned.forEach(function(slug) {
                        var r = reports.find(function(x) { return x.slug === slug; });
                        var row = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"]');
                        if (r && row) {
                            var cells = row.querySelectorAll('td');
                            if (cells[3]) cells[3].innerHTML = _opsStatusCell(r, {}, false);
                            if (cells[7]) _opsRefreshActions(cells[7], r, false, false);
                            if (_opsExpandedSlugs[slug]) {
                                _opsUpdateHealthStrip(slug, {});
                                if (!_opsSelectedRunIds[slug]) {
                                    _opsSetTerminalState(slug, _opsIsFailedStatus(r.build_status || r.last_status) ? 'Failed' : 'Last run',
                                        _opsIsFailedStatus(r.build_status || r.last_status), null);
                                    _opsLoadLog(slug);
                                }
                            }
                        }
                        if (r && _opsIsFailedStatus(r.build_status || r.last_status)) {
                            addError(slug, r.name || slug, r.last_error || ((r.build_status || r.last_status) + ': ' + slug));
                        }
                    });
                    _opsApplyFilterToRows(status, focusedSlug);
                    return _opsFetchRunStats(isCurrent).then(function(updated) {
                        if (!updated || !isCurrent()) return;
                        transitioned.forEach(function(slug) {
                            var row = document.querySelector('[data-ops-row="' + CSS.escape(slug) + '"]');
                            if (!row) return;
                            var cells = row.querySelectorAll('td');
                            if (cells[4]) cells[4].innerHTML = _opsDurationCell(slug);
                            if (cells[5]) cells[5].innerHTML = _opsMemoryCell(slug);
                            if (_opsExpandedSlugs[slug]) _opsUpdateHealthStrip(slug, {});
                        });
                    });
                })
                .catch(function() {})]);
    }
    _opsApplyFilterToRows(status, focusedSlug);
    return historyRefresh;
}

function _opsScheduleStatusPoll(delay) {
    clearTimeout(_opsStatusTimer);
    if (!_opsPageActive) return;
    _opsStatusTimer = setTimeout(function() {
        if (!_opsPageActive) return;
        if (viewMode !== 'ops' || document.hidden || _opsStatusInFlight) {
            _opsScheduleStatusPoll(_opsStatusDelay);
            return;
        }
        _opsStatusInFlight = true;
        var revision = _opsStatusRevision;
        var cycle = ++_opsStatusCycle;
        _opsFetchSystemStatus()
            .then(function(status) { return _opsApplyStatus(status, revision, cycle); })
            .catch(function() {})
            .finally(function() {
                if (cycle !== _opsStatusCycle) return;
                _opsStatusInFlight = false;
                if (_opsPageActive) _opsScheduleStatusPoll(_opsStatusDelay);
            });
    }, delay == null ? _opsStatusDelay : delay);
}
_opsScheduleStatusPoll();
window.addEventListener('pagehide', function() {
    _opsPageActive = false;
    if (_opsTracked) { clearTimeout(_opsTracked.timer); if (_opsTracked.ctrl) _opsTracked.ctrl.abort(); _opsTracked.inFlight = false; }
    _opsStatusRevision++;
    _opsStatusCycle++;
    clearTimeout(_opsStatusTimer);
    if (_opsSystemStatusController) _opsSystemStatusController.abort();
    _opsStatusInFlight = false;
    Object.keys(_opsLivePollers).forEach(function(slug) { clearInterval(_opsLivePollers[slug]); });
    _opsLivePollers = {};
    Object.keys(_opsExpandedSlugs).forEach(function(slug) {
        _opsLiveRequests[slug] = (_opsLiveRequests[slug] || 0) + 1;
        _opsAbortHistory(slug);
    });
});
window.addEventListener('pageshow', function(event) {
    if (!event.persisted && _opsPageActive) return;
    _opsPageActive = true;
    if (viewMode === 'ops') {
        _opsResumeTracking();
        Object.keys(_opsExpandedSlugs).forEach(_opsStartLivePoll);
        _opsScheduleStatusPoll(0);
    }
});

/* ── Registry loading ──
   The dashboard reads the registry in bounded slices (GET /api/registry with
   ?page=): each request touches one slice of rows and every row has the
   registry shape. A normal studio fits in the first slices and is held
   completely, so tabs, search and sorting work on the whole set instantly.
   Only a studio beyond CATALOG_AUTOLOAD rows leaves the remainder on the
   server: "Show more" loads further slices and search asks the server. */
var CATALOG_SLICE = 50;
/* apps.core.limits.INLINE_LIMIT, handed over by the page; 500 when absent. */
var CATALOG_AUTOLOAD = (P && P.inline_limit) || 500;
var CATALOG_RETRY_MS = [1000, 3000, 8000];
var _catalogTotal = 0;
var _catalogSlices = 0;            /* slices of CATALOG_SLICE rows already held */
var _catalogRun = 0;               /* a newer load supersedes older ones */
var _catalogController = null;
var _catalogInterrupted = false;
var _catalogSearchTimer = null;
var _catalogSearchController = null;
var _catalogMoreBusy = false;
var _includeUnavailable = false;
var _catalogCommittedUnavailable = false;
var _catalogSelectionState = '';
var discoveryToggle = document.getElementById('showUnavailable');
if (discoveryToggle) discoveryToggle.checked = false;
if (discoveryToggle) discoveryToggle.addEventListener('change', function() {
    _includeUnavailable = this.checked;
    _catalogSelectionState = 'loading';
    document.getElementById('discoveryHelp').hidden = !this.checked;
    clearTimeout(_catalogSearchTimer);
    if (_catalogSearchController) _catalogSearchController.abort();
    _catalogSearchController = null;
    if (_catalogMoreController) _catalogMoreController.abort();
    _catalogMoreController = null;
    _catalogMoreBusy = false;
    _catalogCancelNavigation();
    _catalogAnnounceLoading();
    render();
    _catalogRefresh();
});

function _catalogRestoreSelection() {
    _includeUnavailable = _catalogCommittedUnavailable;
    _catalogSelectionState = '';
    if (discoveryToggle) {
        discoveryToggle.checked = _includeUnavailable;
        document.getElementById('discoveryHelp').hidden = !_includeUnavailable;
    }
}

function _catalogPartial() { return _catalogSlices * CATALOG_SLICE < _catalogTotal; }

function _catalogKey(r) { return r.id != null ? 'id:' + r.id : 'slug:' + r.slug; }

function _catalogMerge(base, extra) {
    var seen = Object.create(null);
    base.forEach(function(r) { seen[_catalogKey(r)] = true; });
    return base.concat(extra.filter(function(r) {
        var key = _catalogKey(r);
        if (seen[key]) return false;
        seen[key] = true;
        return true;
    }));
}

function _catalogUrl(page, limit, extra, kind) {
    var qs = new URLSearchParams();
    qs.set('kind', kind || (IS_ANALYSES_PAGE ? 'analysis' : 'report'));
    if (!kind && !IS_ANALYSES_PAGE && _includeUnavailable) qs.set('include_unavailable', '1');
    qs.set('page', page);
    qs.set('limit', limit);
    Object.keys(extra || {}).forEach(function(key) {
        [].concat(extra[key]).forEach(function(value) { qs.append(key, value); });
    });
    return apiUrl('/api/registry') + '?' + qs.toString();
}

/* One slice (CATALOG_SLICE rows). A response over the server's byte ceiling is
   asked again as smaller pages covering the same rows. */
function _catalogSlice(k, extra, signal, limit, kind) {
    limit = limit || CATALOG_SLICE;
    var per = CATALOG_SLICE / limit, first = (k - 1) * per + 1;
    var result = { reports: [], total: 0 };
    function next(j) {
        if (j >= per) return Promise.resolve(result);
        return boundedFetch(_catalogUrl(first + j, limit, extra, kind), { cache: 'no-store', redirect: 'error', signal: signal }, 15000)
            .then(function(r) {
                if (!r.ok) { var error = new Error('Registry request failed'); error.retryable = r.status >= 500 || r.status === 429; throw error; }
                return r.json();
            })
            .then(function(body) {
                if (body.state === 'oversized' && limit > 5) {
                    return _catalogSlice(k, extra, signal, limit === CATALOG_SLICE ? 25 : 5, kind);
                }
                if (!Array.isArray(body.reports)) throw new Error('Registry slice unavailable');
                result.total = body.pagination ? body.pagination.total : body.reports.length;
                result.reports = result.reports.concat(body.reports);
                return next(j + 1);
            });
    }
    return next(0);
}

/* Slices first..last of one query, fetched together, merged in registry order. */
function _catalogRange(extra, signal, first, last, known, kind) {
    var calls = [];
    for (var k = first; k <= last; k++) calls.push(_catalogSlice(k, extra, signal, null, kind));
    return Promise.all(calls).then(function(parts) {
        var rows = known || [];
        parts.forEach(function(part) { rows = _catalogMerge(rows, part.reports); });
        return rows;
    });
}

function _catalogLoadAll(signal, kind, query) {
    return _catalogSlice(1, null, signal, null, kind).then(function(head) {
        var slices = Math.max(1, Math.ceil(head.total / CATALOG_SLICE));
        var held = Math.min(slices, CATALOG_AUTOLOAD / CATALOG_SLICE);
        return _catalogRange(null, signal, 2, held, head.reports, kind).then(function(rows) {
            var snapshot = { rows: rows, total: head.total, slices: held };
            if (!query || held * CATALOG_SLICE >= head.total) return snapshot;
            // A saved search beyond the inline bound is primary destination content.
            var extra = { q: query };
            return _catalogSlice(1, extra, signal, null, kind).then(function(matches) {
                var pages = Math.min(Math.max(1, Math.ceil(matches.total / CATALOG_SLICE)), CATALOG_AUTOLOAD / CATALOG_SLICE);
                return _catalogRange(extra, signal, 2, pages, matches.reports, kind);
            }).then(function(matches) { snapshot.rows = _catalogMerge(rows, matches); return snapshot; });
        });
    });
}

/* Beyond the inline bound, favorites/recent are supplementary reads. They
   cannot hold the primary destination or repaint a different catalog. */
function _catalogLoadSupplement() {
    if (!_catalogPartial()) return;
    var run = _catalogRun, controller = new AbortController();
    if (_catalogSupplementController) _catalogSupplementController.abort();
    _catalogSupplementController = controller;
    var extras = [_catalogSlice(1, { tab: '_favorites' }, controller.signal).then(function(f) {
        return _catalogRange({ tab: '_favorites' }, controller.signal, 2, Math.min(4, Math.ceil(f.total / CATALOG_SLICE)), f.reports);
    })];
    var recent = getRecent();
    if (recent.length) extras.push(_catalogSlice(1, { tab: '_recent', recent: recent }, controller.signal).then(function(r) { return r.reports; }));
    Promise.all(extras).then(function(parts) {
        if (controller.signal.aborted || run !== _catalogRun) return;
        parts.forEach(function(part) { _catalogFavorites(part); reports = _catalogMerge(reports, part); }); render();
    }).catch(function() {});
}
var _catalogSupplementController = null;

function _catalogDelay(ms, signal) {
    return new Promise(function(resolve, reject) {
        var timer = setTimeout(resolve, ms);
        signal.addEventListener('abort', function() { clearTimeout(timer); reject(new DOMException('aborted', 'AbortError')); });
    });
}

/* A failed read is retried quietly a few times before giving up. */
function _catalogLoadRetrying(signal, attempt, kind, query) {
    return _catalogLoadAll(signal, kind, query).catch(function(error) {
        if (error && error.name === 'AbortError' && signal.aborted) throw error;
        if (error.retryable === false || attempt >= CATALOG_RETRY_MS.length) throw error;
        return _catalogDelay(CATALOG_RETRY_MS[attempt], signal).then(function() {
            return _catalogLoadRetrying(signal, attempt + 1, kind, query);
        });
    });
}

function _catalogAnnounceLoading() {
    var container = document.getElementById('content');
    if (container) container.dataset.catalogReady = 'false';
    window.dispatchEvent(new Event('trellum:catalog-loading'));
}

/* Starts (or restarts) the load; resolves with the rows, rejects when it was
   cancelled or kept failing. */
function _catalogFetch(kind, query) {
    if (_catalogSupplementController) _catalogSupplementController.abort();
    var run = ++_catalogRun;
    if (_catalogController) _catalogController.abort();
    var controller = _catalogController = new AbortController();
    return _catalogLoadRetrying(controller.signal, 0, kind, query).then(function(snapshot) {
        if (run !== _catalogRun) throw new DOMException('superseded', 'AbortError');
        _catalogController = null;
        _catalogTotal = snapshot.total; _catalogSlices = snapshot.slices;
        _catalogFavorites(snapshot.rows);
        return snapshot.rows;
    }, function(error) {
        if (run !== _catalogRun || controller.signal.aborted) {
            throw new DOMException('superseded', 'AbortError');
        }
        _catalogController = null;
        // The bounded request's deadline aborts its own signal, not this
        // catalog's lifecycle. Exhausted timeouts must finish loading as failures.
        if (error && error.name === 'AbortError') {
            throw new DOMException('Catalog request timed out', 'TimeoutError');
        }
        throw error;
    });
}

/* Reload after the page was restored or the catalog came back from a report:
   same rows in the same place, only fresher. */
function _catalogRefresh() {
    _catalogAnnounceLoading();
    return _catalogFetch(null, _catalogInitialized ? searchQuery : new URL(_catalogHere).searchParams.get('q')).then(function(rows) {
        _catalogCommittedUnavailable = _includeUnavailable;
        _catalogSelectionState = '';
        reports = rows;
        if (!_catalogInitialized) { _initStudios(); readFromUrl(); _catalogInitialized = true; }
        _seedErrorLog();
        var error = document.querySelector('[data-catalog-navigation-error]'); if (error) error.remove();
        render();
        updateErrorBadge(); _catalogLoadSupplement(); _catalogStartSecondary();
    }).catch(function(error) {
        if (error && error.name === 'AbortError') return;
        _catalogRestoreSelection();
        /* Keep what is on screen; the next visit or return tries again. */
        _catalogFailure(new URL(_catalogHere));
        var container = document.getElementById('content');
        if (container && _catalogInitialized) signalCatalogReady(container);
    });
}

function _catalogServerSearch(q) {
    if (_catalogSearchController) _catalogSearchController.abort();
    _catalogSearchController = null;
    if (!q || !_catalogPartial()) return;
    var controller = _catalogSearchController = new AbortController();
    var extra = { q: q };
    _catalogSlice(1, extra, controller.signal).then(function(head) {
        var held = Math.min(Math.max(1, Math.ceil(head.total / CATALOG_SLICE)), CATALOG_AUTOLOAD / CATALOG_SLICE);
        return _catalogRange(extra, controller.signal, 2, held, head.reports);
    }).then(function(rows) {
        if (controller !== _catalogSearchController || searchQuery !== q) return;
        _catalogSearchController = null;
        /* Matches beyond the preloaded rows join the held set; the same local
           filter then shows them. */
        _catalogFavorites(rows);
        reports = _catalogMerge(reports, rows);
        render();
    }).catch(function() {});
}

function catalogMoreHtml(isSearching) {
    if (IS_OPS_PAGE || isSearching || !_catalogPartial()) return '';
    return '<div class="catalog-more"><span>Showing ' + Math.min(_catalogSlices * CATALOG_SLICE, _catalogTotal)
        + ' of ' + _catalogTotal + (IS_ANALYSES_PAGE ? ' analyses' : ' reports') + '</span>'
        + '<button class="ui-btn ghost" type="button" data-catalog-more' + (_catalogMoreBusy ? ' disabled' : '') + '>'
        + (_catalogMoreBusy ? 'Loading…' : 'Show more') + '</button></div>';
}

var _catalogMoreController = null;
function _catalogShowMore() {
    if (_catalogMoreBusy || !_catalogPartial()) return;
    _catalogMoreBusy = true;
    render();
    var first = _catalogSlices + 1;
    var last = Math.min(Math.ceil(_catalogTotal / CATALOG_SLICE), _catalogSlices + CATALOG_AUTOLOAD / CATALOG_SLICE);
    var controller = _catalogMoreController = new AbortController(), run = _catalogRun;
    _catalogRange(null, controller.signal, first, last, []).then(function(rows) {
        if (controller.signal.aborted || run !== _catalogRun) return;
        _catalogFavorites(rows);
        reports = _catalogMerge(reports, rows);
        _catalogSlices = last;
    }).catch(function() {
        if (!controller.signal.aborted && run === _catalogRun) showToast('Could not load more reports', 'error');
    }).then(function() {
        if (controller.signal.aborted || run !== _catalogRun) return;
        _catalogMoreBusy = false;
        render();
    });
}

document.addEventListener('click', function(e) {
    if (e.target.closest && e.target.closest('[data-catalog-more]')) _catalogShowMore();
});

/* The console report host hides the catalog while a report is open. Work still
   in flight is dropped (nothing is painted into a hidden page) and repeated
   once when the catalog returns. */
function _catalogHide() {
    if (IS_OPS_PAGE) return;
    _catalogCancelNavigation(true);
    if (_catalogSupplementController) _catalogSupplementController.abort();
    if (_catalogMoreController) _catalogMoreController.abort();
    _catalogMoreBusy = false;
    clearTimeout(_catalogSearchTimer);
    if (_catalogSearchController) { _catalogSearchController.abort(); _catalogSearchController = null; }
    if (_catalogController) {
        _catalogRun++;
        _catalogController.abort();
        _catalogController = null;
        _catalogInterrupted = true;
    }
}
document.addEventListener('trellum:catalog-hide', _catalogHide);
document.addEventListener('trellum:catalog-return', function() {
    if (IS_OPS_PAGE || _catalogNavigationPending || !_catalogInterrupted) return;
    _catalogInterrupted = false;
    _catalogRefresh();
});
window.addEventListener('pageshow', function(event) {
    if (event.persisted && !IS_OPS_PAGE) _catalogRefresh();
});

/* Only Reports and Analyses in this studio share the mounted catalog. Registry
   requests retain the server's viewer gate and kind filter; no HTML is fetched. */
var _catalogNavigationPending = false, _catalogInitialized = false;
var _catalogNavigationGeneration = 0;
var _catalogNavigationTotals = null;
var _catalogFeedback = null, _catalogCancelPending = null;
var _catalogHere = location.href;
var _catalogIndex = history.state && history.state.tlCatalogNavigation ? history.state.tlCatalogNavigation.index : 0;
var _catalogRestoring = false;
function _catalogTarget(url) {
    if (IS_OPS_PAGE || url.origin !== location.origin || url.hash) return null;
    if (['ops', 'health'].includes(url.searchParams.get('view'))) return null;
    if (url.pathname === P.prefix + '/') return 'report';
    if (url.pathname === P.prefix + '/analyses') return 'analysis';
    return null;
}
function _catalogMark(url) {
    var title = url.pathname.endsWith('/analyses') ? 'Analyses' : 'Reports';
    window.TrellumConsoleShell.setPageTitle(title);
    document.querySelectorAll('.tl-console-nav-section .tl-console-nav-link').forEach(function (link) {
        var active = new URL(link.href).pathname === url.pathname;
        link.classList.toggle('active', active);
        if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    });
    var close = document.querySelector('[data-console-close]'); if (close) close.click();
}
function _catalogCancelNavigation(leaving) {
    ++_catalogNavigationGeneration;
    if (!_catalogNavigationPending) return;
    ++_catalogRun;
    if (_catalogController) _catalogController.abort();
    _catalogController = null;
    if (_catalogNavigationTotals) { _catalogTotal = _catalogNavigationTotals[0]; _catalogSlices = _catalogNavigationTotals[1]; _catalogNavigationTotals = null; }
    if (_catalogFeedback) _catalogFeedback.dispose();
    _catalogFeedback = null; _catalogCancelPending = null;
    _catalogNavigationPending = false;
    document.querySelector('[data-console-catalog]').removeAttribute('data-catalog-navigating');
    _catalogMark(new URL(_catalogHere));
    if (_catalogInitialized) signalCatalogReady(document.getElementById('content'));
    else if (leaving) _catalogInterrupted = true;
    else _catalogRefresh();
}
function _catalogFailure(url) {
    var old = document.querySelector('[data-catalog-navigation-error]'); if (old) old.remove();
    var error = document.createElement('p'); error.dataset.catalogNavigationError = ''; error.setAttribute('role', 'alert');
    error.append(document.createTextNode('This catalog could not load. '));
    var link = document.createElement('a'); link.href = url.href; link.dataset.consoleNative = '1';
    link.textContent = 'Open page directly to retry or sign in again'; error.append(link);
    document.querySelector('[data-console-catalog]').append(error);
    window.dispatchEvent(new Event('trellum:catalog-failed'));
}
function _catalogNavigate(url, options) {
    options = options || {};
    var kind = _catalogTarget(url); if (!kind) return;
    if (window.TrellumConsoleShell.cancelNavigation) window.TrellumConsoleShell.cancelNavigation();
    _catalogCancelNavigation();
    if (!options.pop && (url.href === _catalogHere || (!url.search && url.pathname === new URL(_catalogHere).pathname))) return;
    if (_catalogSelectionState) _catalogRestoreSelection();
    var id = ++_catalogNavigationGeneration;
    var catalog = document.querySelector('[data-console-catalog]');
    var oldPosition = [scrollX, scrollY], oldFocus = document.activeElement;
    var oldTotals = _catalogNavigationTotals = [_catalogTotal, _catalogSlices];
    if (!options.pop) {
        history.replaceState(Object.assign({}, history.state || {}, {
            tlConsoleCatalog: { url: location.pathname + location.search + location.hash, x: scrollX, y: scrollY }
        }), '', location.href);
    }
    clearTimeout(_catalogSearchTimer);
    if (_catalogSearchController) _catalogSearchController.abort();
    _catalogSearchController = null;
    if (_catalogMoreController) _catalogMoreController.abort();
    _catalogMoreBusy = false;
    _catalogNavigationPending = true; catalog.dataset.catalogNavigating = 'true';
    _catalogAnnounceLoading(); _catalogMark(url);
    function cancel() {
        if (id !== _catalogNavigationGeneration) return;
        _catalogCancelNavigation();
        if (options.pop) { _catalogRestoring = true; history.go(_catalogIndex - options.index); }
        window.scrollTo(oldPosition[0], oldPosition[1]);
        if (oldFocus && oldFocus.isConnected) oldFocus.focus({ preventScroll: true });
    }
    _catalogCancelPending = cancel;
    _catalogFeedback = window.TrellumNavigationFeedback.start({ root: catalog,
        label: kind === 'analysis' ? 'Analyses' : 'Reports', cancel: cancel });
    var feedback = _catalogFeedback;
    _catalogFetch(kind, url.searchParams.get('q')).then(function (rows) {
        return feedback.finish().then(function () {
            if (id !== _catalogNavigationGeneration) return;
            feedback.dispose(); _catalogFeedback = null;
            _catalogNavigationTotals = null;
            IS_ANALYSES_PAGE = kind === 'analysis'; P.initial_view = IS_ANALYSES_PAGE ? 'analyses' : 'reports';
            _catalogCommittedUnavailable = false;
            _includeUnavailable = false; _catalogSelectionState = '';
            if (discoveryToggle) {
                discoveryToggle.checked = false;
                discoveryToggle.closest('.catalog-discovery').hidden = IS_ANALYSES_PAGE;
                document.getElementById('discoveryHelp').hidden = true;
                discoveryToggle.closest('.folder-bar').classList.toggle('catalog-admin-discovery', !IS_ANALYSES_PAGE);
            }
            if (!options.pop) {
                ++_catalogIndex;
                var state = Object.assign({}, history.state || {});
                delete state.tlConsoleReport; delete state.tlConsoleCatalog;
                history.pushState(state, '', url.href);
            } else _catalogIndex = options.index;
            _catalogHere = url.href;
            reports = rows; _seedErrorLog(); _initStudios(); _catalogInitialized = true;
            // Each history entry owns its filters, including absent query parameters.
            activeFolder = options.pop ? 'all' : (localStorage.getItem('trellum_portal_tab') || 'all'); searchQuery = '';
            viewMode = options.pop ? 'list' : (localStorage.getItem('trellum_portal_view') === 'cards' ? 'cards' : 'list');
            sortCol = options.pop ? 'last_run' : (localStorage.getItem('trellum_portal_sort_col') || 'last_run');
            sortAsc = options.pop || localStorage.getItem('trellum_portal_sort_asc') !== 'false';
            cardSortCol = options.pop ? 'priority' : (localStorage.getItem('trellum_portal_card_sort') || 'priority');
            document.getElementById('searchInput').value = ''; readFromUrl();
            _catalogNavigationPending = false; catalog.removeAttribute('data-catalog-navigating');
            var title = IS_ANALYSES_PAGE ? 'Analyses' : 'Reports';
            document.title = P.studio.name + ' - ' + title;
            catalog.querySelector('h1').textContent = title;
            var search = document.getElementById('searchInput');
            search.placeholder = 'Search ' + title.toLowerCase() + '…'; search.setAttribute('aria-label', 'Search ' + title.toLowerCase());
            search.parentElement.querySelector('.sr-only').textContent = 'Search ' + title.toLowerCase();
            var error = document.querySelector('[data-catalog-navigation-error]'); if (error) error.remove();
            render(); updateErrorBadge(); _catalogMark(url);
            window.dispatchEvent(new CustomEvent('trellum:catalog-committed'));
            if (options.position) window.scrollTo(options.position.x || 0, options.position.y || 0);
            else { window.scrollTo(0, 0); var heading = catalog.querySelector('h1'); heading.tabIndex = -1;
                if (!heading.getClientRects().length) heading = document.querySelector('[data-console-page-title]');
                heading.tabIndex = -1; heading.focus({ preventScroll: true }); }
            _catalogLoadSupplement(); _catalogStartSecondary();
        });
    }).catch(function (error) {
        if (id !== _catalogNavigationGeneration) return;
        feedback.finish().then(function () {
            if (id !== _catalogNavigationGeneration) return;
            feedback.dispose(); _catalogFeedback = null; _catalogNavigationPending = false;
            catalog.removeAttribute('data-catalog-navigating');
            _catalogTotal = oldTotals[0]; _catalogSlices = oldTotals[1];
            _catalogNavigationTotals = null;
            _catalogMark(new URL(_catalogHere));
            if (options.pop && _catalogIndex !== options.index) { _catalogRestoring = true; history.go(_catalogIndex - options.index); }
            _catalogFailure(url);
            if (_catalogInitialized) signalCatalogReady(document.getElementById('content'));
        });
    });
}
if (!IS_OPS_PAGE) {
    document.addEventListener('click', function (event) {
        var link = event.target.closest && event.target.closest('a[href]');
        if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey ||
                link.hasAttribute('download') || link.hasAttribute('data-console-native') || (link.target && link.target !== '_self') ||
                (window.TrellumConsoleReportHost && window.TrellumConsoleReportHost.isActive())) return;
        var url = new URL(link.href);
        if (!_catalogTarget(url)) { if (link.closest('[data-console-nav]')) _catalogCancelNavigation(); return; }
        if (window.TrellumSettingsForms && !event.trellumLeaveConfirmed && !window.TrellumSettingsForms.confirmLeave(document)) { event.preventDefault(); return; }
        event.preventDefault(); _catalogNavigate(url);
    });
    window.addEventListener('popstate', function (event) {
        if (_catalogRestoring) { _catalogRestoring = false; return; }
        if (event.state && event.state.tlConsoleReport) { _catalogCancelNavigation(); return; }
        var saved = event.state && event.state.tlCatalogNavigation;
        if (!saved || !_catalogTarget(new URL(location.href))) return;
        if (window.TrellumSettingsForms && !window.TrellumSettingsForms.confirmLeave(document)) {
            _catalogRestoring = true; history.go(_catalogIndex - saved.index); return;
        }
        if (location.href === _catalogHere && !_catalogNavigationPending) return;
        _catalogNavigate(new URL(location.href), { pop: true, index: saved.index, position: event.state.tlConsoleCatalog });
    });
    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && _catalogFeedback) {
            event.preventDefault(); if (_catalogCancelPending) _catalogCancelPending();
        }
    });
    window.addEventListener('pagehide', _catalogHide);
}

var _catalogSecondaryStarted = false;
function _catalogStartSecondary() {
    if (_catalogSecondaryStarted) return;
    _catalogSecondaryStarted = true;
    migrateLegacyFavorites().then(loadFavorites).then(function() {
        if (viewMode !== 'ops' || activeFolder === '_favorites') render();
    }).catch(function() {});
    loadSubscriptions().then(function() {
        if (viewMode !== 'ops') render();
    }).catch(function() {});
}

/* ── Boot ──
   Primary registry rows render first; optional user indicators load separately. */
function boot() {
    /* Chrome affordances that depend only on the server context.
       Logout lives in the shell's user menu only — the dashboard's duplicate
       icon button went when the two header bars merged. */
    /* Studio tab bar: on narrow screens the rail scrolls horizontally, so
       bring the active tab into view (a no-op when everything fits).
       base.html carries the same snippet for the mgmt surface. */
    var tabRail = document.querySelector('.studio-tabs-rail');
    if (tabRail && tabRail.scrollWidth > tabRail.clientWidth) {
        var activeTab = tabRail.querySelector('.active');
        if (activeTab && activeTab.scrollIntoView) {
            activeTab.scrollIntoView({ block: 'nearest', inline: 'center' });
        }
    }

    /* Operations reads its report list from the bounded Operations endpoint;
       the first render reuses that read instead of repeating it. */
    var registryLoaded = IS_OPS_PAGE
        ? _opsFetchCatalog().then(function() { _opsBootReadAt = Date.now(); }).catch(function() { reports = []; })
        : _catalogFetch(null, new URLSearchParams(location.search).get('q'))
            .then(function(rows) { reports = rows; })
            .catch(function(error) {
                if (error && error.name === 'AbortError') throw error;
                _catalogFailure(new URL(location.href));
                throw error;
            });
    registryLoaded.then(function() {
        _seedErrorLog();
        _initStudios();

        /* ── Read URL state (overrides localStorage) then render ── */
        readFromUrl(); _catalogInitialized = true;
        // render() first: the error-log button now lives in the summary bar
        // it builds (renderSummary), not static shell markup, so it must
        // exist before updateErrorBadge() looks it up.
        render();
        updateErrorBadge();
        if (!IS_OPS_PAGE) _catalogLoadSupplement();
        _catalogStartSecondary();
    }).catch(function() {});
}
boot();
/* (The footer deploy-hash indicator was removed with the global shell;
   the build version remains available on /api/version.) */
