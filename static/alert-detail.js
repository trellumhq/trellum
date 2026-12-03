(function () {
  'use strict';

  document.addEventListener('submit', function (ev) {
    var form = ev.target && ev.target.closest && ev.target.closest('form[data-test-now]');
    if (!form) return;
    if (form.dataset.submitting === '1') {
      ev.preventDefault();
      return;
    }
    form.dataset.submitting = '1';

    var btn = form.querySelector('button[type="submit"], button');
    if (btn) {
      if (!btn.dataset.originalHtml) btn.dataset.originalHtml = btn.innerHTML;
      btn.disabled = true;
      btn.setAttribute('aria-busy', 'true');
      btn.classList.add('is-testing');
      var spin = document.createElement('span');
      spin.className = 'al-spin';
      spin.setAttribute('aria-hidden', 'true');
      btn.replaceChildren(spin, document.createTextNode(' Testing\u2026'));
    }

    var heading = document.getElementById('alRunLogHeading');
    if (heading && !document.querySelector('[data-al-pending]')) {
      var empty = document.querySelector('[data-al-empty]');
      if (empty) empty.hidden = true;

      var row = document.createElement('div');
      row.className = 'al-run al-run-pending';
      row.setAttribute('data-al-pending', '');
      row.setAttribute('role', 'status');
      row.setAttribute('aria-live', 'polite');

      var head = document.createElement('div');
      head.className = 'al-run-head';
      var icon = document.createElement('span');
      icon.className = 'al-spin al-spin-accent';
      icon.setAttribute('aria-hidden', 'true');
      var title = document.createElement('span');
      title.className = 'al-run-title';
      title.textContent = 'Testing alert rule\u2026';
      var badge = document.createElement('span');
      badge.className = 'ui-badge accent';
      badge.textContent = 'Test';
      var pulse = document.createElement('span');
      pulse.className = 'al-run-pulse';
      pulse.setAttribute('aria-hidden', 'true');
      head.append(icon, title, badge, pulse);

      var msg = document.createElement('p');
      msg.className = 'al-run-msg';
      msg.textContent = 'Evaluating your instructions against the latest report snapshot. Nobody is emailed and cooldown is unchanged.';
      row.append(head, msg);
      heading.insertAdjacentElement('afterend', row);
    }
  });

  window.addEventListener('pageshow', function (ev) {
    if (!ev.persisted) return;
    document.querySelectorAll('form[data-test-now]').forEach(function (form) {
      delete form.dataset.submitting;
      var btn = form.querySelector('button[type="submit"], button');
      if (btn) {
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
        btn.classList.remove('is-testing');
        if (btn.dataset.originalHtml) btn.innerHTML = btn.dataset.originalHtml;
      }
    });
    document.querySelectorAll('[data-al-pending]').forEach(function (node) { node.remove(); });
    var empty = document.querySelector('[data-al-empty]');
    if (empty) empty.hidden = false;
  });
})();
