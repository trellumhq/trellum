/* Data sources management & editor interactions (extracted from settings.html for strict CSP). */
function dsPageConfig() {
  var el = document.getElementById('ds-page-config');
  if (!el) return { orgPage: false, maxUploadBytes: 0, testUrlBase: '/api/datasources/' };
  return {
    orgPage: el.dataset.orgPage === '1' || el.dataset.orgPage === 'true',
    maxUploadBytes: Number(el.dataset.maxUploadBytes || 0) || 0,
    testUrlBase: el.dataset.testUrlBase || '/api/datasources/'
  };
}

(function () {
  var typeFieldsEl = document.getElementById('type-fields');
  if (!typeFieldsEl) return;
  var TYPE_FIELDS = JSON.parse(typeFieldsEl.textContent);
  var form = document.getElementById('ds-form') || document.getElementById('ds-editor');
  if (!form) return;
  var typeSelect = form.querySelector('select[name="type"]');
  if (!typeSelect) return;
  var pathInput = form.querySelector('input[name="path"]');
  var uploadBox = form.querySelector('input[name="upload"]');
  var gitWarning = document.getElementById('ds-git-warning');
  var pathLabel = form.querySelector('[data-f="path"] > label');
  var pathHelp = form.querySelector('[data-f="path"] .helptext');
  var filePathLabel = pathLabel ? pathLabel.dataset.fileLabel || pathLabel.textContent : 'Path';
  var aiVisibilityTypes = (form.dataset.dsAiTypes || '').split(' ');
  var guide = document.querySelector('[data-ds-guide]');
  var guidance = guide ? JSON.parse(document.getElementById('ds-connector-guidance').textContent) : {};
  if (guide) typeSelect.addEventListener('change', function () {
    var connector = guidance[typeSelect.value];
    guide.hidden = !connector;
    if (!connector) return;
    guide.querySelector('[data-ds-guide-icon]').src = connector.icon;
    guide.querySelector('[data-ds-guide-name]').textContent = connector.name;
    guide.querySelector('[data-ds-guide-text]').textContent = connector.text;
    guide.querySelector('[data-ds-guide-beta]').hidden = !connector.beta;
  });

  function applyType(event) {
    var relevant = (TYPE_FIELDS[typeSelect.value] || []).slice();
    var scalar = relevant.indexOf('value') !== -1;
    var clear = form.querySelector('[name="clear_value"]');
    if (scalar && clear && clear.type !== 'hidden') relevant.push('clear_value');
    var value = form.querySelector('[name="value"]');
    var secret = form.querySelector('[name="secret"]');
    var reference = form.querySelector('[name="secret_reference"]');
    if (value) {
      var masked = typeSelect.value === 'secret' || (secret && secret.checked) || (reference && reference.value);
      // Keep multiline replacements as textareas: password inputs discard line breaks.
      var multiline = ['text', 'json'].indexOf(typeSelect.value) !== -1;
      var boolean = typeSelect.value === 'boolean' && !masked;
      var tag = multiline ? 'TEXTAREA' : boolean ? 'SELECT' : 'INPUT';
      var preserveFocus = document.activeElement === value && (!event || event.type !== 'change');
      if (value.tagName !== tag && preserveFocus && !value._dsPendingWidget) {
        value._dsPendingWidget = true;
        value.addEventListener('blur', function () { this._dsPendingWidget = false; applyType(); }, {once: true});
      }
      if (value.tagName !== tag && form.getAttribute('aria-busy') !== 'true' && !preserveFocus) {
        var replacement = document.createElement(tag.toLowerCase());
        Array.from(value.attributes).forEach(function (attr) { if (['type', 'value', 'rows', 'step'].indexOf(attr.name) === -1) replacement.setAttribute(attr.name, attr.value); });
        if (boolean) [['', 'No value'], ['true', 'True'], ['false', 'False']].forEach(function (option) {
          replacement.add(new Option(option[1], option[0]));
        });
        replacement.value = value.value;
        if (multiline) replacement.rows = 5;
        value.replaceWith(replacement);
        value = replacement;
        if (window.TrellumSettingsForms) TrellumSettingsForms.trackControls(form, [value]);
      }
      if (value.tagName === 'INPUT') {
        value.type = masked ? 'password' : typeSelect.value === 'number' ? 'number' : 'text';
        if (value.type === 'number') value.step = 'any';
      }
      value.autocomplete = masked ? 'off' : '';
      var valueRow = value.closest('[data-f="value"]');
      if (valueRow) {
        var help = valueRow.querySelector('.ui-help');
        if (!help) { help = document.createElement('span'); help.className = 'ui-help'; valueRow.appendChild(help); }
        help.textContent = masked
          ? (multiline ? 'Replacement text is visible while editing and cleared after saving. ' : '') + (clear && clear.type !== 'hidden' ? 'Blank keeps the saved secret. ' : '') + 'Saved secrets are never shown again.'
          : 'Available to reports that list this source.';
      }
      if (reference && reference.value) relevant = relevant.filter(function (name) { return name !== 'value'; });
    }
    if (typeSelect.value === 'secret') relevant = relevant.filter(function (name) { return name !== 'secret'; });
    var tlsMode = form.querySelector('[name="tls_mode"]');
    var tlsCa = form.querySelector('[name="tls_ca_cert"]');
    var tlsCaRow = form.querySelector('[data-f="tls_ca_cert"]');
    var showCa = tlsMode && (tlsMode.value === 'verify-full' || (tlsCa && tlsCa.value.trim() !== '') || (tlsCaRow && tlsCaRow.querySelector('.ui-field-error')));
    if (relevant.indexOf('tls_ca_cert') !== -1 && !showCa) {
      relevant = relevant.filter(function (name) { return name !== 'tls_ca_cert'; });
    }
    document.querySelectorAll('[data-ds-connection-only]').forEach(function (node) { node.hidden = scalar; node.style.display = scalar ? 'none' : ''; });
    if (aiVisibilityTypes.includes(typeSelect.value)) relevant.push('ai_discoverable');
    form.querySelectorAll('[data-f]').forEach(function (row) {
      var initialError = !event && row.querySelector('.ui-field-error');
      row.hidden = !initialError && !relevant.includes(row.dataset.f);
    });
    form.querySelectorAll('[data-ds-fields]').forEach(function (section) {
      var fields = Array.from(section.querySelectorAll('[data-f]'));
      section.hidden = fields.length > 0 && fields.every(function (row) { return row.hidden; });
    });
    /* Same "path" field, but for a spreadsheet it is a URL or ID, not a file. */
    var sheet = typeSelect.value === 'google_sheets';
    if (pathLabel) pathLabel.textContent = sheet ? 'Spreadsheet URL or ID' : filePathLabel;
    if (pathHelp) pathHelp.hidden = sheet;
  }

  /* Uploading INTO reports/ is allowed but pointless: the next pull of that
     report overwrites it. Warn rather than block — the combination is legal
     and the person may know something we do not. */
  var IS_ORG_PAGE = dsPageConfig().orgPage;
  function applyGitWarning() {
    if (!pathInput || !uploadBox) return;
    var rel = (pathInput.value || '').replace(/\\/g, '/').replace(/^\.?\//, '');
    var fileSource = (TYPE_FIELDS[typeSelect.value] || []).includes('upload');
    var risky = !IS_ORG_PAGE && fileSource && uploadBox.checked && rel.indexOf('reports/') === 0;
    if (gitWarning) gitWarning.hidden = !risky;
  }

  var currentType = typeSelect.value;
  var betaTypes = (form.dataset.dsBetaTypes || '').split(' ');
  typeSelect.addEventListener('change', function () {
    var nextType = typeSelect.value;
    if (currentType !== nextType && (betaTypes.includes(currentType) || betaTypes.includes(nextType))) {
      (form.dataset.dsBetaSecrets || '').split(' ').forEach(function (name) {
        var field = form.elements.namedItem(name);
        if (field) field.value = '';
      });
    }
    currentType = nextType;
  });
  typeSelect.addEventListener('change', applyType);
  typeSelect.addEventListener('change', applyGitWarning);
  ['secret', 'secret_reference', 'tls_mode'].forEach(function (name) { var control = form.querySelector('[name="' + name + '"]'); if (control) control.addEventListener('change', applyType); });
  if (pathInput) pathInput.addEventListener('input', applyGitWarning);
  if (uploadBox) uploadBox.addEventListener('change', applyGitWarning);
  form.addEventListener('settings:success', applyType);
  applyType();
  applyGitWarning();
})();

document.addEventListener('click', function (event) {
  var testBtn = event.target.closest('[data-ds-test][data-ds-test-name]');
  if (testBtn) {
    var tr = testBtn.closest('tr');
    testSource(tr ? tr.dataset.sourceId : '', testBtn.dataset.dsTestName, testBtn);
    return;
  }
  var link = event.target.closest('[data-ds-cancel]');
  if (!link) return;
  var form = link.closest('form') || document.querySelector('#ds-editor');
  if (form && form.classList.contains('is-dirty')
      && !confirm('Discard unsaved changes and return to data sources?')) {
    event.preventDefault();
  }
});

/* Native popovers keep row actions above the table's scrolling boundary.
   They are nonmodal groups of ordinary links/buttons, using normal Tab order. */
var dsActionMenuCount = 0;
function dsActionMenu(row) {
  var cell = row.querySelector('[data-label="Actions"]');
  var menu = cell.querySelector('[data-ds-action-menu]');
  if (menu) return menu;
  menu = document.createElement('div');
  menu.id = 'ds-actions-new-' + (++dsActionMenuCount);
  menu.className = 'ds-action-menu';
  menu.dataset.dsActionMenu = '';
  menu.setAttribute('popover', 'auto');
  menu.setAttribute('role', 'group');
  menu.setAttribute('aria-label', 'Actions for ' + row.dataset.sourceName);
  var trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.className = 'ui-btn ghost';
  trigger.dataset.dsMore = '';
  trigger.setAttribute('popovertarget', menu.id);
  trigger.setAttribute('aria-controls', menu.id);
  trigger.setAttribute('aria-expanded', 'false');
  trigger.setAttribute('aria-label', 'More actions for ' + row.dataset.sourceName);
  trigger.textContent = 'More ⋯';
  while (cell.firstChild) menu.appendChild(cell.firstChild);
  cell.classList.add('ui-row-actions', 'ds-actions');
  cell.appendChild(trigger);
  cell.appendChild(menu);
  return menu;
}
document.addEventListener('toggle', function (event) {
  var menu = event.target;
  if (!menu.matches('[data-ds-action-menu]')) return;
  var trigger = menu.closest('tr').querySelector('[data-ds-more]');
  var open = menu.matches(':popover-open');
  trigger.setAttribute('aria-expanded', String(open));
  if (open) {
    window.TrellumConsoleShell.placeActionMenu(trigger, menu, function () { menu.hidePopover(); });
  } else {
    window.TrellumConsoleShell.releaseActionMenu(menu);
  }
}, true);
document.addEventListener('keydown', function (event) {
  if (event.key !== 'Escape') return;
  var menu = document.querySelector('[data-ds-action-menu]:popover-open');
  if (!menu) return;
  event.preventDefault();
  menu.hidePopover();
  menu.closest('tr').querySelector('[data-ds-more]').focus({preventScroll:true});
}, true);
document.addEventListener('click', function (event) {
  var action = event.target.closest('[data-ds-action-menu] a, [data-ds-action-menu] button');
  if (!action) return;
  var menu = action.closest('[data-ds-action-menu]');
  setTimeout(function () {
    if (event.defaultPrevented || !menu.matches(':popover-open')) return;
    menu.hidePopover();
    menu.closest('tr').querySelector('[data-ds-more]').focus({preventScroll:true});
  }, 0);
});

/* ── Uploads ──────────────────────────────────────────────────────────────
   XHR rather than fetch: only XHR reports upload progress, and these files
   are the ones big enough to need it. */
var DS_MAX_UPLOAD_BYTES = dsPageConfig().maxUploadBytes;

function dsFormatSize(n) {
  var units = ['B', 'KB', 'MB', 'GB'];
  var i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + ' ' + units[i];
}

function dsFileControls(row, filename) {
  var input = row.querySelector('.ds-file-input');
  if (!input) return;
  var actions = input.closest('[data-ds-file-controls]') || input.closest('td');
  var name = row.querySelector('[data-ds-filename]');
  if (!name) {
    name = document.createElement('span');
    name.className = 'muted';
    name.dataset.dsFilename = '';
    (row.querySelector('[data-ds-file]') || actions).prepend(name);
  }
  name.textContent = filename || 'No file uploaded';
  var form = row.querySelector('[data-ds-remove]');
  if (!form) {
    form = document.createElement('form');
    form.method = 'post';
    form.className = 'inline';
    form.dataset.dsRemove = '';
    form.dataset.settingsForm = '';
    form.dataset.settingsSave = '';
    [['csrfmiddlewaretoken', getCookie('csrftoken')], ['action', 'remove']].forEach(function (entry) {
      var field = document.createElement('input');
      field.type = 'hidden'; field.name = entry[0]; field.value = entry[1];
      form.appendChild(field);
    });
    var button = document.createElement('button');
    button.type = 'submit'; button.className = 'ui-btn ghost ds-remove-file';
    button.textContent = 'Remove';
    form.appendChild(button);
    actions.appendChild(form);
    TrellumSettingsForms.init(form);
  }
  form.action = input.dataset.url;
  var status = form.querySelector('[data-settings-dirty-status]');
  if (status) status.textContent = '';
  form.querySelectorAll('[data-settings-error]').forEach(function (error) { error.remove(); });
  form.hidden = !filename;
  form.style.display = filename ? '' : 'none';
}

document.addEventListener('submit', function (event) {
  if (!event.target.matches('[data-ds-remove]')) return;
  var row = event.target.closest('tr');
  if (row._dsFileBusy) { event.preventDefault(); return; }
  row._dsFileBusy = true;
  row.querySelector('[data-ds-result]').textContent = '';
  row.querySelector('.ds-progress').hidden = true;
  row.querySelector('.ds-file-input').disabled = true;
  var more = row.querySelector('[data-ds-more]');
  if (more) more.disabled = true;
});
function dsReleaseRemove(event) {
  if (!event.target.matches('[data-ds-remove]')) return;
  var row = event.target.closest('tr');
  row._dsFileBusy = false;
  row.querySelector('.ds-file-input').disabled = false;
  var more = row.querySelector('[data-ds-more]');
  if (more) more.disabled = false;
}
document.addEventListener('settings:error', dsReleaseRemove);
document.addEventListener('settings:success', function (event) {
  if (!event.target.matches('[data-ds-remove]')) return;
  dsReleaseRemove(event);
  var data = event.detail;
  var row = event.target.closest('tr');
  if (!data.removed) return;
  row._dsGeneration = (row._dsGeneration || 0) + 1;
  row.dataset.revision = data.revision;
  dsFileControls(row, '');
  row.querySelector('[data-ds-upload-label]').textContent = 'Upload file';
  var download = row.querySelector('[data-ds-download]');
  if (download) download.remove();
  var progress = row.querySelector('.ds-progress');
  if (progress) progress.hidden = true;
  dsBadge(row, data.badge, data.label, data.detail);
  var result = row.querySelector('[data-ds-result]');
  result.textContent = 'File removed. Takes effect on the next build.';
  result.style.color = 'var(--text2)';
  var input = row.querySelector('.ds-file-input');
  var details = input.closest('details');
  (details && !details.open ? details.querySelector('summary') : input).focus({preventScroll:true});
});

function dsUpload(input) {
  if (!input.files || !input.files.length) return;
  if (input.closest('tr')._dsFileBusy) return;
  var file = input.files[0];
  var pk = input.dataset.pk;
  var box = document.getElementById('ds-progress-' + pk);
  var bar = box.querySelector('.ds-progress-bar span');
  var label = box.querySelector('.ds-progress-label');
  var result = document.getElementById('test-result-' + pk);
  var row = input.closest('tr');
  row._dsGeneration = (row._dsGeneration || 0) + 1;
  var generation = row._dsGeneration;
  input.value = '';
  box.hidden = true;

  var maxBytes = dsPageConfig().maxUploadBytes || DS_MAX_UPLOAD_BYTES;
  if (maxBytes && file.size > maxBytes) {
    result.textContent = '✗ ' + dsFormatSize(file.size) + ' is over the '
      + dsFormatSize(maxBytes) + ' limit for this portal.';
    result.style.color = 'var(--red)';
    return;
  }

  result.textContent = '';
  box.hidden = false;
  bar.style.width = '0%';
  label.textContent = 'Starting…';
  input.disabled = true;
  row._dsFileBusy = true;
  var moreButton = row.querySelector('[data-ds-more]');
  if (moreButton) moreButton.disabled = true;
  var removeButton = row.querySelector('[data-ds-remove] button');
  if (removeButton) removeButton.disabled = true;
  function releaseFileAction() {
    input.disabled = false;
    row._dsFileBusy = false;
    if (removeButton) removeButton.disabled = false;
    if (moreButton) moreButton.disabled = false;
  }

  var data = new FormData();
  data.append('file', file);
  var xhr = new XMLHttpRequest();
  xhr.open('POST', input.dataset.url);
  xhr.setRequestHeader('X-CSRFToken', getCookie('csrftoken'));
  xhr.withCredentials = true;
  xhr.timeout = 120000;

  xhr.upload.addEventListener('progress', function (e) {
    if (row._dsGeneration !== generation) return;
    if (!e.lengthComputable) return;
    var pct = Math.round((e.loaded / e.total) * 100);
    bar.style.width = pct + '%';
    label.textContent = pct === 100 ? 'Saving file…' : pct + '% — ' + dsFormatSize(e.loaded)
      + ' of ' + dsFormatSize(e.total);
  });

  xhr.addEventListener('load', function () {
    releaseFileAction();
    if (row._dsGeneration !== generation) return;
    var body = {};
    try { body = JSON.parse(xhr.responseText); } catch (e) { /* non-JSON error page */ }
    if (xhr.status === 200 && body.ok) {
      bar.style.width = '100%';
      label.textContent = 'Uploaded ' + (body.size_label || '') + '. Takes effect on the next build.';
      row.dataset.revision = body.revision;
      row.dataset.sourceId = body.source_id;
      dsBadge(row, body.badge || 'ok', body.label || 'Connected', body.detail || body.size_label || 'File uploaded.');
      dsFileControls(row, body.filename || file.name);
      input.parentElement.querySelector('[data-ds-upload-label]').textContent = 'Replace';
      input.parentElement.classList.remove('primary');
      input.parentElement.classList.add('ghost');
      if (body.download_url && !row.querySelector('[data-ds-download]')) {
        var download = document.createElement('a');
        download.className = 'ui-btn ghost';
        download.dataset.dsDownload = '';
        download.href = body.download_url;
        download.textContent = 'Download';
        dsActionMenu(row).prepend(download);
      }
      return;
    }
    box.hidden = true;
    result.textContent = '✗ ' + (body.error || body.message || ('Upload failed (' + xhr.status + ')'));
    result.style.color = 'var(--red)';
  });

  xhr.addEventListener('error', function () {
    releaseFileAction();
    if (row._dsGeneration !== generation) return;
    box.hidden = true;
    result.textContent = 'Upload outcome unconfirmed — the connection dropped. Check the current file before trying again.';
    result.style.color = 'var(--red)';
  });

  xhr.addEventListener('timeout', function () {
    releaseFileAction();
    if (row._dsGeneration !== generation) return;
    box.hidden = true;
    result.textContent = 'Upload outcome unconfirmed. Check the current file before trying again.';
  });
  xhr.send(data);
}

document.addEventListener('change', function (event) {
  if (event.target.matches('.ds-file-input')) dsUpload(event.target);
});

function getCookie(name) {
  var m = document.cookie.match('(^|;)\\s*' + name + '\\s*=\\s*([^;]+)');
  return m ? decodeURIComponent(m.pop()) : '';
}

function dsBadge(row, color, text, detail) {
  var badge = row.querySelector('[data-ds-badge]');
  badge.className = 'ui-badge ' + color;
  // Keep this presentation pattern in sync with datasource_status_label.
  var timestamp = /^(Last confirmed at|Failed at) (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2} \S+)$/.exec(text);
  if (timestamp) {
    var label = document.createElement('span');
    label.append(timestamp[1]);
    timestamp.slice(2).forEach(function (part) {
      var chunk = document.createElement('span');
      chunk.className = 'ds-status-part';
      chunk.textContent = part;
      label.append(' ', chunk);
    });
    badge.replaceChildren(label);
  } else {
    badge.textContent = text;
  }
  row.querySelector('[data-ds-detail]').textContent = detail || '';
}

function testSource(id, name, btn) {
  var row = btn.closest('tr');
  return dsTest(row, dsPageConfig().testUrlBase + encodeURIComponent(name) + '/test', row.dataset.revision, null, btn);
}

function dsTest(row, url, revision, form, btn, draftBody) {
  var out = row.querySelector('[data-ds-result]');
  row._dsGeneration = (row._dsGeneration || 0) + 1;
  var generation = row._dsGeneration;
  var formGeneration = form ? (draftBody ? form._dsGeneration : form._dsSubmittedGeneration) : null;
  var status = form && !draftBody ? form.querySelector('[data-settings-dirty-status]') : null;
  btn = btn || row.querySelector('[data-ds-test]');
  var token = {};
  row._dsTestToken = token;
  if (form) form._dsTestingRow = row;
  function current() {
    return row._dsGeneration === generation && (!form || form._dsGeneration === formGeneration);
  }
  if (btn) btn.disabled = true;
  out.textContent = draftBody ? 'Testing draft…' : form ? 'Saved. Testing connection…' : 'Testing…';
  row.querySelector('[data-ds-detail]').textContent = '';
  out.style.color = 'var(--text2)';
  dsBadge(row, 'info', 'Testing…');
  if (!current()) {
    dsBadge(row, 'warn', 'Not confirmed');
    out.textContent = 'Saved. There are newer unsaved changes.';
  }
  var body = draftBody || new FormData();
  if (revision) body.append('revision', revision);
  var controller = new AbortController();
  var timeout;
  var deadline = new Promise(function (resolve, reject) {
    timeout = setTimeout(function () {
      controller.abort();
      reject(new Error('Connection test timed out. Try Test again.'));
    }, 30000);
  });
  var response = fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'X-CSRFToken': getCookie('csrftoken') },
    body: body,
    signal: controller.signal
  }).then(function (r) { return r.json(); });
  return Promise.race([response, deadline])
    .then(function (data) {
      if (!current() || (revision && data.revision && data.revision !== revision && !data.stale)) return;
      out.textContent = (data.ok ? '✓ ' : '✗ ') + (data.detail || data.error || '');
      out.style.color = data.ok ? 'var(--green)' : 'var(--red)';
      dsBadge(row, data.stale ? 'warn' : (data.badge || (data.ok ? 'ok' : 'fail')), data.stale ? 'Test again' : (draftBody ? (data.ok ? 'Draft confirmed (unsaved)' : 'Draft test failed') : data.label || (data.ok ? 'Last confirmed just now' : 'Failed just now')));
      if (form && form.getAttribute('id') === 'ds-editor' && !draftBody && !data.stale) {
        document.querySelector('[data-ds-saved-evidence]').textContent = data.label || (data.ok ? 'Last confirmed just now' : 'Failed just now');
      }
      if (status) {
        status.textContent = data.stale ? 'Saved. Configuration changed; test again.' : 'Saved. ' + (data.ok ? 'Connection confirmed.' : 'Connection test failed: ' + (data.detail || data.error || 'Try again.'));
      }
    })
    .catch(function (e) {
      if (!current()) return;
      var detail = controller.signal.aborted ? 'Connection test timed out. Try Test again.' : 'Connection test unavailable. Try Test again.';
      out.textContent = detail;
      out.style.color = 'var(--red)';
      dsBadge(row, 'warn', 'Not confirmed');
      if (status) status.textContent = 'Saved. ' + detail;
    })
    .finally(function () {
      clearTimeout(timeout);
      if (btn && row._dsTestToken === token) btn.disabled = btn.hasAttribute('data-ds-test') && form && form.getAttribute('id') === 'ds-editor' && form.classList.contains('is-dirty');
    });
}

function dsOpenLinkedFileDetails() {
  if (!location.hash.startsWith('#ds-row-')) return;
  var row = document.getElementById(location.hash.slice(1));
  var details = row && row.querySelector('[data-ds-source-details]:has([data-ds-file])');
  if (details) details.open = true;
}

window.addEventListener('hashchange', dsOpenLinkedFileDetails);
document.addEventListener('click', function (event) {
  var link = event.target.closest('a[href^="#ds-row-"]');
  if (link && link.hash === location.hash) dsOpenLinkedFileDetails();
});
dsOpenLinkedFileDetails();

function dsSourceDetails(copy) {
  var details = copy.querySelector('[data-ds-source-details]');
  if (details) return details;
  details = document.createElement('details');
  details.className = 'ds-source-details';
  details.dataset.dsSourceDetails = '';
  var summary = document.createElement('summary');
  var type = document.createElement('span');
  type.className = 'muted ds-source-type';
  var typeLabel = document.createElement('span');
  typeLabel.dataset.dsSummaryType = '';
  type.appendChild(typeLabel);
  var label = document.createElement('span');
  label.className = 'ds-details-label';
  label.dataset.dsDetailsLabel = '';
  summary.append(type, label);
  details.appendChild(summary);
  copy.appendChild(details);
  return details;
}

function dsSavedRow(data) {
  var rows = Array.from(document.querySelectorAll('tr[data-source-name]'));
  var row = rows.find(function (r) { return r.dataset.sourceId === String(data.source_id); })
    || rows.find(function (r) { return r.dataset.sourceName === data.source_name; });
  if (!row) {
    row = document.createElement('tr');
    var cols = ['Source', 'Scope', 'Status', 'Used by', 'AI access', 'Actions'];
    cols.forEach(function (name) {
      var cell = document.createElement('td');
      cell.dataset.label = name;
      row.appendChild(cell);
    });
    row.querySelector('[data-label="AI access"]').textContent = '—';
    var identity = document.createElement('div');
    identity.className = 'ds-source-identity';
    var iconWrap = document.createElement('span');
    iconWrap.className = 'ds-source-icon';
    var icon = new Image(22, 22);
    icon.alt = '';
    icon.dataset.dsIcon = '';
    iconWrap.appendChild(icon);
    var copy = document.createElement('div');
    copy.className = 'ds-source-copy';
    copy.dataset.dsSourceCopy = '';
    var type = document.createElement('span');
    type.className = 'muted ds-source-type';
    var typeLabel = document.createElement('span');
    typeLabel.dataset.dsType = '';
    type.appendChild(typeLabel);
    copy.appendChild(type);
    identity.append(iconWrap, copy);
    row.querySelector('[data-label="Source"]').appendChild(identity);
    var badge = document.createElement('span');
    badge.dataset.dsBadge = '';
    var detail = document.createElement('span');
    detail.dataset.dsDetail = '';
    detail.className = 'muted';
    var result = document.createElement('div');
    result.dataset.dsResult = '';
    result.setAttribute('role', 'status');
    var statusCell = row.querySelector('[data-label="Status"]');
    [badge, detail, result].forEach(function (element) { statusCell.appendChild(element); });
    row.querySelector('[data-label="Used by"]').textContent = '—';
    var tableBody = document.querySelector('table.ds-table tbody');
    var empty = tableBody.querySelector('.ui-empty');
    if (empty) empty.closest('tr').remove();
    tableBody.appendChild(row);
  }
  row.dataset.sourceId = data.source_id;
  row.dataset.sourceName = data.source_name;
  row.dataset.revision = data.revision;
  row.id = 'ds-row-' + data.source_name;
  var sourceCell = row.querySelector('[data-label="Source"]');
  var sourceCopy = sourceCell.querySelector('[data-ds-source-copy]');
  var name = sourceCopy.querySelector('[data-ds-record], [data-ds-name]');
  var recordUrl = data.record_url || data.edit_url;
  if (recordUrl) {
    if (!name || name.tagName !== 'A') {
      var link = document.createElement('a');
      link.dataset.dsRecord = '';
      link.dataset.consoleNav = '';
      if (name) name.replaceWith(link);
      else sourceCopy.prepend(link);
      name = link;
    }
    name.href = recordUrl;
  } else if (!name || name.tagName === 'A') {
    var plainName = document.createElement('strong');
    plainName.dataset.dsName = '';
    if (name) name.replaceWith(plainName);
    else sourceCopy.prepend(plainName);
    name = plainName;
  }
  name.textContent = data.source_name;
  var details = dsSourceDetails(sourceCopy);
  var description = sourceCell.querySelector('[data-ds-description]');
  if (!description) {
    description = document.createElement('span');
    description.dataset.dsDescription = '';
    description.className = 'muted';
    details.appendChild(description);
  }
  description.textContent = data.description || '';
  description.hidden = !data.description;
  var scope = document.createElement('span');
  scope.className = 'scope-chip ' + (data.source_scope === 'org' ? 'org' : 'studio');
  scope.textContent = data.source_scope === 'org' ? 'Shared by organization' : 'Studio-owned';
  row.querySelector('[data-label="Scope"]').replaceChildren(scope);
  sourceCopy.querySelector('[data-ds-type]').textContent = data.type_label;
  details.querySelector('[data-ds-summary-type]').textContent = data.type_label;
  sourceCopy.querySelectorAll('[data-ds-beta]').forEach(function (badge) { badge.remove(); });
  if (data.source_beta) {
    sourceCopy.querySelectorAll('[data-ds-type], [data-ds-summary-type]').forEach(function (type) {
      var badge = document.createElement('span');
      badge.dataset.dsBeta = '';
      badge.className = 'ui-badge info';
      badge.textContent = 'Beta';
      type.after(' ', badge);
    });
  }
  if (data.source_icon_url) sourceCell.querySelector('[data-ds-icon]').src = data.source_icon_url;
  row.querySelector('[data-ds-result]').id = 'test-result-' + data.source_id;
  var actions = dsActionMenu(row);
  var download = actions.querySelector('[data-ds-download]');
  if (!download && data.download_url) {
    download = document.createElement('a');
    download.className = 'ui-btn ghost';
    download.dataset.dsDownload = '';
    download.textContent = 'Download';
    actions.prepend(download);
  }
  if (download && !data.download_url) download.remove();
  else if (download) download.href = data.download_url;
  var edit = actions.querySelector('[data-ds-edit]');
  if (!edit && data.can_edit) {
    edit = document.createElement('a');
    edit.className = 'ui-btn ghost';
    edit.dataset.dsEdit = '';
    edit.textContent = 'Edit';
    actions.appendChild(edit);
  }
  if (edit) edit.setAttribute('href', data.edit_url || '?edit=' + data.source_id);
  var configure = actions.querySelector('[data-ds-configure]');
  if (data.configured && configure) {
    configure.textContent = data.configure_url ? 'Edit credentials' : 'Manage in organization →';
    configure.setAttribute('href', data.configure_url || data.edit_url);
  }
  if (data.can_edit) dsDeleteForm(actions, data);
  var upload = row.querySelector('.ds-file-input');
  if (data.upload_url && !upload) {
    var uploadLabel = document.createElement('label');
    uploadLabel.className = 'ui-btn ghost';
    upload = document.createElement('input');
    upload.type = 'file';
    upload.className = 'ds-file-input';
    var uploadText = document.createElement('span');
    uploadText.dataset.dsUploadLabel = '';
    uploadText.textContent = 'Upload file';
    uploadLabel.appendChild(upload);
    uploadLabel.appendChild(uploadText);
    var fileBlock = document.createElement('div');
    fileBlock.className = 'ds-file';
    fileBlock.dataset.dsFile = '';
    var fileControls = document.createElement('div');
    fileControls.className = 'ds-file-controls';
    fileControls.dataset.dsFileControls = '';
    fileControls.appendChild(uploadLabel);
    fileBlock.appendChild(fileControls);
    details.appendChild(fileBlock);
    var progress = document.createElement('div');
    progress.className = 'ds-progress';
    progress.hidden = true;
    var progressBar = document.createElement('div');
    progressBar.className = 'ds-progress-bar';
    progressBar.appendChild(document.createElement('span'));
    var progressLabel = document.createElement('div');
    progressLabel.className = 'muted ds-progress-label';
    progress.appendChild(progressBar);
    progress.appendChild(progressLabel);
    row.querySelector('[data-label="Status"]').appendChild(progress);
  }
  if (upload) {
    if (!data.upload_url) {
      upload.closest('[data-ds-file]').remove();
      row.querySelector('.ds-progress').remove();
    }
    else {
      upload.dataset.pk = data.source_id;
      upload.dataset.name = data.source_name;
      upload.dataset.url = data.upload_url;
      var remove = row.querySelector('[data-ds-remove]');
      if (remove) remove.action = data.upload_url;
      else dsFileControls(row, '');
      row.querySelector('.ds-progress').id = 'ds-progress-' + data.source_id;
    }
  }
  details.querySelector('[data-ds-details-label]').textContent = data.upload_url ? 'File details' : 'Details';
  var hasDetails = Boolean(data.description || data.upload_url || details.querySelector('[data-ds-declaration]'));
  details.hidden = !hasDetails;
  if (!hasDetails) details.open = false;
  var test = actions.querySelector('[data-ds-test]');
  if (!test) {
    test = document.createElement('button');
    test.type = 'button';
    test.className = 'ui-btn ghost';
    test.dataset.dsTest = '';
    test.textContent = 'Test';
    actions.appendChild(test);
  }
  test.disabled = false;
  test.removeAttribute('title');
  test.dataset.dsTestName = data.source_name;
  return row;
}

function dsPostForm(container, url, action, identity, text) {
  var nativeForm = document.createElement('form');
  nativeForm.className = 'inline';
  nativeForm.method = 'post';
  nativeForm.setAttribute('action', url);
  var csrf = document.querySelector('input[name="csrfmiddlewaretoken"]');
  [['action', action], identity, ['csrfmiddlewaretoken', csrf ? csrf.value : '']].forEach(function (entry) {
    var field = document.createElement('input');
    field.type = 'hidden';
    field.name = entry[0];
    field.value = entry[1];
    nativeForm.appendChild(field);
  });
  var button = document.createElement('button');
  button.type = 'submit';
  button.className = 'ui-btn danger';
  button.textContent = text;
  nativeForm.appendChild(button);
  container.appendChild(nativeForm);
  return nativeForm;
}

function dsDeleteForm(actions, data) {
  var nativeForm = Array.from(actions.querySelectorAll('form')).find(function (form) {
    return form.querySelector('input[name="action"][value="delete"]');
  });
  if (!nativeForm) nativeForm = dsPostForm(actions, data.delete_url || location.pathname, 'delete', ['id', data.source_id], 'Delete');
  nativeForm.setAttribute('action', data.delete_url || location.pathname);
  nativeForm.querySelector('input[name="id"]').value = data.source_id;
  nativeForm.dataset.confirm = 'Delete data source “' + data.source_name + '”?' + (data.source_scope === 'org' ? ' It disappears from EVERY studio in the organization.' : '') + ' Reports that reference it stop building.';
}

document.querySelectorAll('#ds-form, #ds-configure, #ds-editor').forEach(function (form) {
  form._dsGeneration = 0;
  var editor = form.getAttribute('id') === 'ds-editor';
  if (editor) form._dsTestingRow = document.getElementById('ds-editor-status');
  if (editor) {
    var savedButton = form._dsTestingRow.querySelector('[data-ds-test]');
    savedButton.addEventListener('click', function () {
      if (form.dataset.testUrl && !form.classList.contains('is-dirty')) {
        form._dsSubmittedGeneration = form._dsGeneration;
        dsTest(form._dsTestingRow, form.dataset.testUrl, form.dataset.savedRevision, form, savedButton);
      }
    });
  }
  function scalarType() {
    var type = form.querySelector('[name="type"]');
    return type && ['string', 'secret', 'text', 'number', 'boolean', 'json'].indexOf(type.value) !== -1;
  }
  function invalidateTest() {
    if (!form._dsTestingRow) return;
    form._dsTestingRow._dsGeneration += 1;
    if (scalarType()) {
      form._dsTestingRow.querySelector('[data-ds-result]').textContent = 'Unsaved changes.';
      return;
    }
    if (editor) form._dsTestingRow.querySelector('[data-ds-test]').disabled = true;
    dsBadge(form._dsTestingRow, 'warn', editor ? 'Draft changed' : 'Not confirmed');
    form._dsTestingRow.querySelector('[data-ds-result]').textContent = editor ? 'Test draft or save changes to confirm this configuration.' : 'Save changes to test the new configuration.';
  }
  function edited() { form._dsGeneration += 1; invalidateTest(); }
  form.addEventListener('input', edited);
  form.addEventListener('change', edited);
  form.addEventListener('submit', function () { form._dsSubmittedGeneration = form._dsGeneration; invalidateTest(); }, true);
  if (editor) {
    form.querySelector('[data-ds-draft-test]').addEventListener('click', function (event) {
      if (!form.reportValidity() || form.getAttribute('aria-busy') === 'true') return;
      var body = new FormData(form);
      body.set('action', 'test_draft');
      var org = form.querySelector('[name="org_level"]');
      var revision = org && org.checked ? form.dataset.orgRevision : form.dataset.revision;
      dsTest(form._dsTestingRow, form.getAttribute('action') || location.href, revision, form, event.currentTarget, body);
    });
  }
  form.addEventListener('settings:success', function (event) {
    var data = event.detail;
    if (data.redirect) return;
    if (!data.test_url && !data.source_type) return;
    if (editor) {
      form.dataset.revision = data.editor_revision || data.revision;
      form.dataset.orgRevision = data.org_revision || '';
      form.dataset.testUrl = data.test_url;
      form.dataset.savedRevision = data.revision;
      if (form.querySelector('[name="name"]')) {
        form.setAttribute('action', data.edit_url);
        history.replaceState(history.state, '', data.edit_url);
      }
      document.querySelector('[data-ds-saved-evidence]').textContent = data.label + (data.detail ? ' · ' + data.detail : '');
      document.querySelectorAll('[data-ds-editor-name]').forEach(function (name) { name.textContent = data.source_name; });
      var savedScope = document.querySelector('[data-ds-saved-scope]');
      if (savedScope) savedScope.textContent = scalarType()
        ? (data.source_scope === 'org' ? 'Available to reports in this organization that list the source.' : 'Available to reports in this studio that list the source.')
        : (data.source_scope === 'org' ? 'Organization credentials shared with every studio.' : 'Credentials for this studio.');
      var savedType = document.querySelector('[data-ds-editor-type]');
      if (savedType) savedType.textContent = data.source_type;
      var beta = document.querySelector('[data-ds-editor-beta]');
      if (beta) beta.hidden = !data.source_beta;
      var row = form._dsTestingRow;
      if (!data.test_url) {
        dsBadge(row, data.badge || '', data.label);
        row.querySelector('[data-ds-detail]').textContent = data.detail || '';
        row.querySelector('[data-ds-result]').textContent = form._dsGeneration !== form._dsSubmittedGeneration ? 'Saved. There are newer unsaved changes.' : '';
        return;
      }
      row.querySelector('[data-ds-test]').disabled = form._dsGeneration !== form._dsSubmittedGeneration;
      if (form._dsGeneration !== form._dsSubmittedGeneration) {
        dsBadge(row, 'warn', 'Draft changed');
        row.querySelector('[data-ds-result]').textContent = 'Saved. There are newer unsaved changes.';
      } else dsTest(row, data.test_url, data.revision, form, row.querySelector('[data-ds-test]'));
      return;
    }
    if (form.getAttribute('id') === 'ds-form') {
      form.querySelector('button[type="submit"]').textContent = 'Save changes';
      document.querySelector('[data-ds-form-title]').textContent = 'Edit “' + data.source_name + '”';
      if (!form.querySelector('[data-ds-cancel]')) {
        var cancel = document.createElement('a');
        cancel.className = 'ui-btn ghost';
        cancel.dataset.dsCancel = '';
        cancel.textContent = 'Cancel';
        cancel.setAttribute('href', location.pathname);
        (form.querySelector('.ui-form-actions') || form).appendChild(cancel);
      }
    } else if (data.remove_credentials && !form.parentElement.querySelector('[data-ds-remove-credentials]')) {
      var remove = dsPostForm(form.parentElement, form.getAttribute('action') || location.pathname, 'remove_credentials', ['name', data.source_name], 'Remove credentials');
      remove.dataset.dsRemoveCredentials = '';
      remove.dataset.confirm = 'Remove the stored credentials for “' + data.source_name + '”? Reports that read from it wait until new ones are added.';
    }
    var row = dsSavedRow(data);
    dsTest(row, data.test_url, data.revision, form);
  });
});

window.addEventListener('pagehide', function () {
  document.querySelectorAll('[data-source-name], [data-ds-status]').forEach(function (row) { row._dsGeneration = (row._dsGeneration || 0) + 1; });
});
window.addEventListener('pageshow', function (event) {
  if (event.persisted && document.querySelector('[data-settings-refresh="datasources"]') && window.TrellumSettingsForms) {
    TrellumSettingsForms.refreshRegions(['datasources']).catch(function () {
      var region = document.querySelector('[data-settings-refresh="datasources"]');
      if (!region.querySelector('[data-ds-refresh-error]')) {
        var error = document.createElement('p');
        error.dataset.dsRefreshError = '';
        error.setAttribute('role', 'status');
        error.textContent = 'Data source status could not refresh. Return to this page again to update it.';
        region.prepend(error);
      }
    });
  }
});
