/* Organization permission group detail interactions (tabs, effective preview, studio access toggles). */
(function () {
  function syncStudioAccess(form) {
    var role = form.querySelector('select[name="role"]');
    var scope = form.querySelector('select[name="viewer_scope"]');
    var picker = form.querySelector('[data-report-picker]');
    if (!role || !scope || !picker) return;
    var selected = scope.querySelector('option[value="selected"]');
    if (selected && form.hasAttribute('data-selected-blocked')) selected.disabled = true;
    var isViewer = role.value === 'viewer';
    scope.disabled = !isViewer;
    picker.hidden = !(isViewer && scope.value === 'selected');
  }

  function initStudioAccessForms(root) {
    (root || document).querySelectorAll('[data-studio-access]').forEach(syncStudioAccess);
  }

  document.addEventListener('change', function (event) {
    var target = event.target;
    if (!target) return;
    if (target.matches('[data-group-tab-select]')) {
      location.href = target.value;
      return;
    }
    if (target.matches('[data-group-effective-member]') && target.form) {
      target.form.submit();
      return;
    }
    var form = target.closest('[data-studio-access]');
    if (form && (target.name === 'role' || target.name === 'viewer_scope')) {
      syncStudioAccess(form);
    }
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { initStudioAccessForms(document); });
  } else {
    initStudioAccessForms(document);
  }
})();
