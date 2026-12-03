(function () {
  'use strict';
  var form = document.querySelector('form[data-alert-editor]');
  if (!form) return;
  var result = document.getElementById('alertPreview');
  var version = 0, controller = null, button = form.querySelector('[data-alert-preview]');
  var priorFocus = null, priorPosition = null;
  var interaction = 0, interactionAtStart = 0, previewRunning = false;
  var hasPreview = !result.hidden && result.childElementCount > 0;
  var nativeDisabledButtons = [];

  function syncScheduleFields() {
    var trigger = (form.querySelector('input[name="trigger"]:checked') || {}).value;
    var freqEl = form.querySelector('[name="freq"]');
    var freq = freqEl ? freqEl.value : '';
    form.querySelectorAll('[data-schedule]').forEach(function (el) {
      var on = trigger === 'schedule';
      if (el.hasAttribute('data-freq')) on = on && el.getAttribute('data-freq') === freq;
      if (el.hasAttribute('data-not-hourly')) on = on && freq !== 'hourly';
      if (el.hasAttribute('data-hourly')) on = on && freq === 'hourly';
      el.hidden = !on;
      el.querySelectorAll('input,select').forEach(function (field) { field.disabled = !on; });
    });
  }
  form.addEventListener('change', syncScheduleFields);
  form.addEventListener('reset', function () { setTimeout(syncScheduleFields, 0); });
  form.addEventListener('settings:saved', syncScheduleFields);
  syncScheduleFields();

  var timezone = form.querySelector('#id_timezone');
  if (timezone && form.hasAttribute('data-browser-timezone-default')) {
    var timezoneHelp = form.querySelector('[data-timezone-default-help]');
    try {
      var browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (browserZone && Array.prototype.some.call(timezone.options, function (option) { return option.value === browserZone; })) {
        timezone.value = browserZone;
        if (timezone._trellumChoice) timezone._trellumChoice.refresh();
        if (timezoneHelp) timezoneHelp.textContent = 'Defaults to this browser’s timezone (' + browserZone.replace(/_/g, ' ') + '); you can change it.';
      } else if (timezoneHelp) {
        timezoneHelp.textContent = 'Browser timezone unavailable; using UTC. You can change it.';
      }
    } catch (error) {
      if (timezoneHelp) timezoneHelp.textContent = 'Browser timezone unavailable; using UTC. You can change it.';
    }
  }

  document.addEventListener('focusin', function (event) {
    if (event.target !== button && event.target !== document.body) {
      if (previewRunning) interaction++;
    }
  });
  ['wheel', 'touchstart'].forEach(function (type) {
    document.addEventListener(type, function () { if (previewRunning) interaction++; }, { passive: true });
  });
  document.addEventListener('pointerdown', function (event) {
    if (previewRunning && event.target !== button) interaction++;
  });
  document.addEventListener('keydown', function (event) {
    if (previewRunning && ['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].indexOf(event.key) >= 0) interaction++;
  });

  button.addEventListener('pointerdown', function () {
    priorFocus = document.activeElement;
    priorPosition = { x: scrollX, y: scrollY };
  });

  function clearErrors() {
    form.querySelectorAll('[data-alert-error]').forEach(function (node) { node.remove(); });
    form.querySelectorAll('[data-alert-invalid]').forEach(function (field) {
      if (field.dataset.alertErrorId) {
        var ids = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(function (id) {
          return id && id !== field.dataset.alertErrorId;
        });
        if (ids.length) field.setAttribute('aria-describedby', ids.join(' '));
        else field.removeAttribute('aria-describedby');
        delete field.dataset.alertErrorId;
      }
      field.removeAttribute('aria-invalid');
      delete field.dataset.alertInvalid;
    });
  }
  function cancelPending(message, clearResult) {
    version++;
    if (controller) controller.abort();
    controller = null;
    previewRunning = false;
    priorFocus = null;
    priorPosition = null;
    button.disabled = false;
    button.classList.remove('loading');
    button.setAttribute('aria-busy', 'false');
    result.setAttribute('aria-busy', 'false');
    if (clearResult) {
      result.hidden = true;
      result.replaceChildren();
    }
    if (message) status(message);
  }
  function status(text) {
    var node = form.querySelector('[data-alert-preview-status]');
    if (!node) {
      node = document.createElement('span');
      node.setAttribute('data-alert-preview-status', '');
      node.setAttribute('role', 'status');
      node.setAttribute('aria-live', 'polite');
      button.insertAdjacentElement('afterend', node);
    }
    node.textContent = text;
  }
  function invalidate() {
    var hadPreview = previewRunning || hasPreview;
    hasPreview = false;
    cancelPending(hadPreview ? 'Draft changed. Test it again to see current results.' : '', true);
    clearErrors();
  }
  function showErrors(errors) {
    Object.keys(errors || {}).forEach(function (name, idx) {
      var fields = Array.prototype.filter.call(form.elements, function (field) { return field.name === name; });
      var message = document.createElement('span');
      message.setAttribute('data-alert-error', '');
      message.className = 'settings-form-error';
      message.id = (form.getAttribute('id') || 'alertForm') + '-preview-error-' + idx;
      message.textContent = [].concat(errors[name]).join(' ');
      if (fields.length) {
        var last = fields[fields.length - 1];
        var recipientPicker = last.closest('[data-recipient-picker]');
        var picker = recipientPicker && recipientPicker.querySelector('.recipient-picker');
        var choicePicker = last.closest('.ui-choice-picker');
        if (picker) picker.insertAdjacentElement('afterend', message);
        else if (choicePicker) choicePicker.insertAdjacentElement('afterend', message);
        else (last.closest('.ui-field') || last).insertAdjacentElement('beforeend', message);
        fields.forEach(function (field) {
          field.setAttribute('aria-invalid', 'true');
          field.dataset.alertInvalid = '1';
          field.dataset.alertErrorId = message.id;
          field.setAttribute('aria-describedby', ((field.getAttribute('aria-describedby') || '') + ' ' + message.id).trim());
        });
      } else if (name === '__all__') {
        result.replaceChildren();
        result.appendChild(message);
        result.hidden = false;
      }
    });
  }
  function line(parent, tag, text) {
    if (!text) return;
    var node = document.createElement(tag);
    node.textContent = text;
    parent.appendChild(node);
  }
  function show(data) {
    var run = data.result || {};
    result.replaceChildren();
    line(result, 'h2', 'Draft test · ' + (run.condition || run.status || 'Result unavailable'));
    line(result, 'strong', run.title);
    var response = run.response || {};
    line(result, 'p', response.summary || run.message);
    if (response.why_it_matters) {
      line(result, 'h3', 'Why it matters');
      line(result, 'p', response.why_it_matters);
    }
    if (response.what_to_check_next) {
      line(result, 'h3', 'What to check next');
      line(result, 'p', response.what_to_check_next);
    }
    if (run.evidence && run.evidence.length) {
      line(result, 'h3', 'Supporting figures');
      var list = document.createElement('ul');
      run.evidence.forEach(function (item) { line(list, 'li', item); });
      result.appendChild(list);
    }
    var meaning = run.interpretation || {};
    line(result, 'p', 'Window: ' + (meaning.window || 'unavailable') + ' · Timezone: ' +
      (meaning.timezone || 'unavailable') + ' · Scope: ' + (meaning.scope || 'unavailable') +
      ' · Freshness: ' + (meaning.freshness || 'unavailable'));
    line(result, 'p', 'Delivery simulation: ' + (run.simulation || 'unavailable') +
      (run.simulation_reason ? ' · ' + run.simulation_reason : ''));
    line(result, 'p', (run.cost == null ? 'Cost unavailable' : 'Cost $' + (run.cost || '0')) +
      ' · ' + (run.status || 'Result unavailable'));
    if (run.error) {
      var error = document.createElement('p');
      error.setAttribute('role', 'alert');
      error.textContent = run.error;
      result.appendChild(error);
    }
    line(result, 'p', 'Preview only. No delivery or budget warning was sent.');
    result.hidden = false;
    status(data.message || 'Draft tested.');
  }
  function restoreNativeSubmit() {
    delete form.dataset.submitting;
    form.removeAttribute('aria-busy');
    nativeDisabledButtons.forEach(function (entry) { entry.field.disabled = entry.disabled; });
    nativeDisabledButtons = [];
  }
  form.addEventListener('input', invalidate);
  form.addEventListener('change', function () { if (previewRunning || !priorPosition) invalidate(); });
  form.addEventListener('submit', function (event) {
    if (event.submitter !== button) {
      if (!form.hasAttribute('data-settings-save')) {
        if (form.dataset.submitting === '1') {
          event.preventDefault();
          return;
        }
        form.dataset.submitting = '1';
        form.setAttribute('aria-busy', 'true');
        nativeDisabledButtons = Array.prototype.filter.call(form.elements, function (field) {
          return field.type === 'submit' || (field.tagName === 'BUTTON' && !field.type);
        }).map(function (field) {
          var entry = { field: field, disabled: field.disabled };
          field.disabled = true;
          return entry;
        });
        setTimeout(function () { if (event.defaultPrevented) restoreNativeSubmit(); }, 0);
      }
      var hadPreview = previewRunning || hasPreview;
      hasPreview = false;
      cancelPending(hadPreview ? 'Preview result discarded because saving started.' : '', true);
      clearErrors();
      return;
    }
    event.preventDefault();
    if (controller) controller.abort();
    if (!priorPosition) {
      priorFocus = document.activeElement;
      priorPosition = { x: scrollX, y: scrollY };
    }
    var requestVersion = ++version;
    var active = new AbortController();
    var timedOut = false;
    var deadline = setTimeout(function () {
      timedOut = true;
      active.abort();
    }, 30000);
    controller = active;
    previewRunning = true;
    hasPreview = true;
    interactionAtStart = interaction;
    button.disabled = true;
    button.classList.add('loading');
    button.setAttribute('aria-busy', 'true');
    result.hidden = true;
    result.setAttribute('aria-busy', 'true');
    clearErrors();
    status('Testing draft…');
    var body = new FormData(form);
    body.set('action', 'preview');
    fetch(form.getAttribute('action') || location.href, {
      method: 'POST', body: body, credentials: 'same-origin', signal: active.signal,
      redirect: 'error', headers: { 'X-Trellum-Form': '1', Accept: 'application/json' }
    }).then(function (response) {
      return response.json().then(function (data) {
        if (requestVersion !== version || controller !== active) return;
        if (!data || typeof data !== 'object' || Array.isArray(data)) {
          throw new Error('Could not test this draft.');
        }
        if (!response.ok || data.ok !== true) {
          var errors = data.errors || {};
          showErrors(errors);
          throw new Error(data.message || 'Could not test this draft.');
        }
        if (requestVersion === version && controller === active) show(data);
      }, function () {
        throw new Error('Could not test this draft. Please try again.');
      });
    }).catch(function (error) {
      if (requestVersion === version && controller === active) {
        if (timedOut) {
          status('Preview timed out. Your draft is still here; try testing again.');
        } else if (error.name !== 'AbortError') {
          status(error instanceof TypeError ? 'Connection interrupted. Your draft is still here; test again when connected.' : error.message);
        }
      }
    }).finally(function () {
      clearTimeout(deadline);
      if (controller === active) {
        controller = null;
        previewRunning = false;
        button.disabled = false;
        button.classList.remove('loading');
        button.setAttribute('aria-busy', 'false');
        result.setAttribute('aria-busy', 'false');
        var focusLost = document.activeElement === document.body || document.activeElement === button;
        if (interaction === interactionAtStart) {
          if (focusLost) {
            var focus = priorFocus && priorFocus.isConnected && priorFocus !== document.body ? priorFocus : button;
            focus.focus({ preventScroll: true });
          }
          if (priorPosition) window.scrollTo(priorPosition.x, priorPosition.y);
        }
        priorFocus = null;
        priorPosition = null;
      }
    });
  });
  function abortOnLeave() {
    if (controller) {
      version++;
      controller.abort();
      controller = null;
      previewRunning = false;
      button.disabled = false;
      button.classList.remove('loading');
      button.setAttribute('aria-busy', 'false');
      result.setAttribute('aria-busy', 'false');
    }
  }
  window.addEventListener('pageshow', function (ev) { if (ev.persisted) restoreNativeSubmit(); });
  window.addEventListener('pagehide', abortOnLeave);
  document.addEventListener('console:native-start', abortOnLeave);
})();
