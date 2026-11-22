/* Policy mutations use the shared save contract; only observations are polled. */
(function () {
  'use strict';
  var form = document.getElementById('generatedRetentionForm');
  if (!form || form.dataset.retentionBound) return;
  form.dataset.retentionBound = '1';
  var panel = document.getElementById('generatedImpact');
  var confirmForm = document.getElementById('generatedConfirmForm');
  var cancelForm = document.getElementById('generatedCancelForm');
  var status = document.getElementById('generatedImpactStatus');
  var countsList = document.getElementById('generatedImpactCounts');
  var notice = document.getElementById('generatedImpactNotice');
  var details = document.getElementById('generatedImpactDetails');
  var detailsList = document.getElementById('generatedImpactDetailsCounts');
  var detailsNotice = document.getElementById('generatedImpactDetailsNotice');
  var poller = null, generation = 0, activeURL = '', expiryTimer = null;
  var acknowledgement = confirmForm.elements.acknowledge_partial;
  function times() {
    document.querySelectorAll('[data-retention-time]').forEach(function (node) {
      var date = new Date(node.dateTime);
      if (!isNaN(date)) {
        node.textContent = date.toLocaleString() + ' (your time)';
        node.title = date.toUTCString();
      }
    });
  }
  function stopObservation() {
    generation++;
    if (poller) poller.stop();
    poller = null;
    clearTimeout(expiryTimer);
  }
  function clearEstimate() {
    stopObservation(); activeURL = '';
    panel.hidden = true;
    countsList.hidden = true;
    countsList.replaceChildren();
    notice.hidden = true;
    details.hidden = true;
    details.open = false;
    detailsList.replaceChildren();
    detailsNotice.textContent = '';
    acknowledgement.checked = false;
    acknowledgement.disabled = true;
    confirmForm.elements.impact_id.value = '';
    confirmForm.elements.retention_version.value = '';
    confirmForm.querySelector('button').disabled = true;
    acknowledgement.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function observe(statusURL) {
    clearEstimate();
    activeURL = window.TrellumActions.statusURL(statusURL);
    var url = activeURL;
    var current = ++generation;
    panel.hidden = false;
    confirmForm.dispatchEvent(new Event('settings:saved'));
    status.textContent = 'Checking which generated results may be affected…';
    poller = window.TrellumActions.createPoller({
      read: async function (context) {
        var response = await fetch(url, {signal: context.signal, cache: 'no-store', credentials: 'same-origin'});
        if ([401, 403, 404].includes(response.status)) return {state: 'unavailable'};
        if (!response.ok) throw new Error('Impact status unavailable');
        return await response.json();
      },
      isCurrent: function () { return current === generation && form.isConnected; },
      isTerminal: function (data) { return ['ready', 'expired', 'stale', 'scheduled', 'activated', 'canceled', 'unavailable'].includes(data.state); },
      onError: function () {
        acknowledgement.disabled = true;
        confirmForm.querySelector('button').disabled = true;
        status.textContent = 'Impact status unavailable. Checking again while this page is visible.';
      },
      onStatus: function (data) {
        if (data.state !== 'ready') {
          acknowledgement.disabled = true;
          confirmForm.querySelector('button').disabled = true;
          countsList.hidden = true;
          countsList.replaceChildren();
          notice.hidden = true;
          details.hidden = true;
          detailsList.replaceChildren();
          detailsNotice.textContent = '';
          status.textContent = data.state === 'unavailable' ? 'This estimate is no longer available to your account.' :
            ['expired', 'stale', 'canceled'].includes(data.state) ? 'This estimate expired or its policy context changed. Prepare a new estimate.' :
            ['scheduled', 'activated'].includes(data.state) ? 'This estimate has already been confirmed.' : 'Checking which generated results may be affected…';
          return;
        }
        var counts = data.summary;
        var effective = new Date(data.effective_at);
        status.textContent = 'New retention: ' + data.effective_days + ' days' +
          (data.proposed_days === null ? ' (inherits the operator policy)' : '') +
          '. Current retention: ' + (data.old_days ? data.old_days + ' days' : 'off') + '.';
        countsList.replaceChildren();
        [
          [counts.report_generations, 'Published report results'],
          [counts.private_families, 'Private result sets'],
          [counts.query_results, 'Query results'],
          [counts.kept_previews, 'Kept previews included']
        ].forEach(function (row) {
          var item = document.createElement('li');
          item.textContent = row[1] + ': ' + (row[0] || 0) + '.';
          countsList.appendChild(item);
        });
        countsList.hidden = false;
        notice.textContent = (data.partial ? 'This estimate is incomplete; more results may be affected. ' : 'These are estimates; more results may qualify by the start date. ') +
          'Starts no earlier than ' + effective.toLocaleString() + ' (your time). Active work is protected. Nothing is deleted when you confirm.';
        notice.hidden = false;
        detailsList.replaceChildren();
        [
          [data.examined, 'Results checked'],
          [counts.unknown_age, 'Unknown age; cleanup deferred'],
          [counts.unknown_bytes, 'Size unavailable'],
          [counts.unknown_reconstruction, 'Regeneration inputs not verified'],
          [counts.known_deferred, 'Active or reserved work; cleanup deferred'],
          [counts.protection_not_evaluated, 'Other protection checks still required']
        ].forEach(function (row) {
          var item = document.createElement('li');
          item.textContent = row[1] + ': ' + (row[0] || 0) + '.';
          detailsList.appendChild(item);
        });
        detailsNotice.textContent = 'Known stored result bytes: ' + (counts.known_logical_bytes || 0) +
          '. Unknown sizes are excluded. Counts overlap and do not predict exact disk space freed. Cleanup checks each result again. Start time in UTC: ' + effective.toUTCString() + '.';
        details.hidden = false;
        confirmForm.elements.impact_id.value = data.id;
        confirmForm.elements.retention_version.value = data.retention_version;
        acknowledgement.checked = false;
        acknowledgement.disabled = false;
        confirmForm.querySelector('button').disabled = false;
        clearTimeout(expiryTimer);
        expiryTimer = setTimeout(function () {
          if (current !== generation) return;
          acknowledgement.checked = false;
          acknowledgement.disabled = true;
          confirmForm.querySelector('button').disabled = true;
          status.textContent = 'This estimate has expired. Prepare a new estimate before confirming.';
        }, Math.max(0, new Date(data.expires_at).getTime() - Date.now()));
      }
    });
    poller.start();
    if (document.hidden) poller.pause();
  }
  times();
  if (form.dataset.retentionStatusUrl) observe(form.dataset.retentionStatusUrl);
  document.addEventListener('settings:success', function (event) {
    if (![form, confirmForm, cancelForm].includes(event.target)) return;
    times();
    var result = event.detail;
    if (!result) return;
    if (Number.isInteger(result.policy_version)) {
      if (result.policy_version < Number(form.elements.retention_version.value)) return;
      clearEstimate();
      form.elements.retention_version.value = result.policy_version;
      cancelForm.elements.retention_version.value = result.policy_version;
      cancelForm.hidden = !result.retention_pending;
    }
    if (event.target === form && result.status_url) observe(result.status_url);
    if (event.target === confirmForm) cancelForm.querySelector('button').focus({preventScroll: true});
    if (event.target === cancelForm) form.querySelector('button').focus({preventScroll: true});
  });
  document.addEventListener('settings:updated', times);
  document.addEventListener('visibilitychange', function () {
    if (poller) { if (document.hidden) poller.pause(); else { poller.resume(); poller.refresh(); } }
  });
  window.addEventListener('pagehide', stopObservation);
  window.addEventListener('pageshow', function (event) { if (event.persisted && activeURL) observe(activeURL); });
})();
