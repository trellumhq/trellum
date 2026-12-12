/* Hover prefetch: the server answers in ~5ms, so warming the next page on
   pointerover makes navigation feel instant. GET-only, same-origin plain
   paths; query-string links (e.g. /?org=) are skipped because they mutate
   session state, as are api/auth endpoints. */
(function () {
  var seen = {};
  document.addEventListener('pointerover', function (ev) {
    var a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
    if (!a) return;
    var href = a.getAttribute('href');
    if (!href || href[0] !== '/' || seen[href]) return;
    if (href.indexOf('?') !== -1 || href.indexOf('/api/') !== -1 ||
        href.indexOf('/logout') !== -1 || href.indexOf('/r/') !== -1) return;
    seen[href] = 1;
    var link = document.createElement('link');
    link.rel = 'prefetch';
    link.href = href;
    document.head.appendChild(link);
  }, { passive: true });
})();

/* Light/Dark/Auto for the management surface (user menu). Independent of
   the dashboard's fw-theme picker by design. */
function setMgmtTheme(pref) {
  if (window.TrellumConsoleShell && window.TrellumConsoleShell.setTheme) {
    window.TrellumConsoleShell.setTheme(pref);
    return;
  }
  try {
    localStorage.setItem('mgmt-theme', pref);
  } catch (e) {}
  var t = (pref === 'light' || pref === 'dark') ? pref
      : (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  document.documentElement.setAttribute('data-theme', t);
}
/* The native details element opens before its toggle event. Keep the menu
   hidden until its fixed coordinates are ready, including on subsequent opens. */
(function () {
  var open = null;

  document.addEventListener('toggle', function (ev) {
    var d = ev.target;
    if (!d.matches || !d.matches('details.shell-dd')) return;
    var menu = d.querySelector('.shell-menu');
    if (!menu || !d.closest('.ui-table-scroll')) return;
    if (d.open) {
      if (open && open !== d) open.open = false;
      open = d;
      window.TrellumConsoleShell.placeActionMenu(d.querySelector('summary'), menu, function () {
        d.open = false;
      });
    } else {
      window.TrellumConsoleShell.releaseActionMenu(menu);
      if (open === d) open = null;
    }
  }, true);

  document.addEventListener('click', function (ev) {
    if (open && !ev.composedPath().includes(open)) open.open = false;
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape' || ev.defaultPrevented || !open || !open.open) return;
    ev.preventDefault();
    open.open = false;
    open.querySelector('summary').focus({ preventScroll: true });
  });
})();

/* Studio tab bar: on narrow screens the rail scrolls horizontally, so bring
   the active tab into view on load (a no-op when everything already fits). */
(function () {
  var rail = document.querySelector('.studio-tabs-rail');
  if (!rail || rail.scrollWidth <= rail.clientWidth) return;
  var active = rail.querySelector('.active');
  if (active && active.scrollIntoView) {
    active.scrollIntoView({ block: 'nearest', inline: 'center' });
  }
})();

/* Copy buttons rendered by _copy_field.html: copy the sibling value and show
   the inline "copied ✓" badge for a moment. One delegated handler for all. */
document.addEventListener('click', function (ev) {
  var btn = ev.target && ev.target.closest ? ev.target.closest('[data-ui-copy]') : null;
  if (!btn) return;
  var box = btn.closest('.ui-copy');
  var value = box.querySelector('.ui-copy-value');
  if (!value) return;
  var text = value.textContent.trim();
  var done = function () {
    box.classList.add('copied');
    setTimeout(function () { box.classList.remove('copied'); }, 2000);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, function () {});
  } else {
    var ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); done(); } catch (e) { /* nothing to do */ }
    document.body.removeChild(ta);
  }
});

/* Delegated confirmation for destructive forms (CSP-safe replacement for inline onsubmit). */
document.addEventListener('submit', function (ev) {
  var form = ev.target && ev.target.closest ? ev.target.closest('form[data-confirm]') : null;
  if (!form) return;
  var msg = form.getAttribute('data-confirm');
  if (msg && !window.confirm(msg)) ev.preventDefault();
});
