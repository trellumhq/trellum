/* Assistant source grant selector navigation without inline script blocks. */
(function () {
  function syncAudiences() {
    document.querySelectorAll('#source-grant-form, #ds-ai-access-form').forEach(function (form) {
      var audience = form.querySelector('[name="audience"]');
      var people = form.querySelector('[data-source-selected-principals]');
      if (!audience || !people) return;
      people.hidden = audience.value === 'everyone';
      people.style.display = people.hidden ? 'none' : '';
    });
  }
  function followSettingsLink(destination, formId) {
    var link = document.createElement('a');
    link.href = destination;
    link.dataset.settingsLeave = formId;
    document.body.appendChild(link);
    link.click();
    link.remove();
  }
  function navigateToSource(source) {
    var form = document.getElementById('source-grant-form') || document.getElementById('ds-ai-access-form');
    if (!form || !source) return;
    var savedSource = form.dataset.savedSource !== undefined ? form.dataset.savedSource : source.dataset.savedSource;
    if (savedSource === undefined) {
      var defOpt = Array.from(source.options || []).find(function (o) { return o.defaultSelected; });
      savedSource = defOpt ? defOpt.value : '';
    }
    if (source.value === savedSource) return;
    var destination = new URL(location.href);
    destination.searchParams.set('source', source.value);
    destination.searchParams.delete('approve_request');
    followSettingsLink(destination.href, form.id);
    source.value = savedSource;
    source.dispatchEvent(new Event('change', { bubbles: true }));
  }

  document.addEventListener('change', function (event) {
    var source = event.target;
    if (source && source.dataset.studioAccessUrl && source.value) {
      var destination = source.dataset.studioAccessUrl.replace('/__studio__/settings/', '/' + encodeURIComponent(source.value) + '/settings/');
      source.value = '';
      source.dispatchEvent(new Event('change', { bubbles: true }));
      followSettingsLink(destination, 'ds-ai-access-form');
      return;
    }
    if (source && source.name === 'audience') syncAudiences();
    if (!source || source.id !== 'id_datasource') return;
    navigateToSource(source);
  });
  document.addEventListener('settings:updated', syncAudiences);
  document.addEventListener('reset', function () { setTimeout(syncAudiences, 0); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', syncAudiences);
  else syncAudiences();
})();
