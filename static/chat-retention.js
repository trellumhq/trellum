/* Policy mutations use the shared save contract; only observations are polled. */
(function () {
  'use strict';
  function appendRows(list, rows) {
    list.replaceChildren();
    rows.forEach(function (row) {
      var item = document.createElement('li');
      item.textContent = row[1] + ': ' + (row[0] || 0) + '.';
      list.appendChild(item);
    });
  }
  function bind(cfg) {
    var form = document.getElementById(cfg.formId);
    if (!form || form.dataset.retentionBound) return;
    form.dataset.retentionBound = '1';
    var panel = document.getElementById(cfg.panelId);
    var confirmForm = document.getElementById(cfg.confirmFormId);
    var cancelForm = document.getElementById(cfg.cancelFormId);
    var status = document.getElementById(cfg.statusId);
    var countsList = document.getElementById(cfg.countsId);
    var notice = document.getElementById(cfg.noticeId);
    var details = cfg.detailsId ? document.getElementById(cfg.detailsId) : null;
    var detailsList = cfg.detailsCountsId ? document.getElementById(cfg.detailsCountsId) : null;
    var detailsNotice = cfg.detailsNoticeId ? document.getElementById(cfg.detailsNoticeId) : null;
    var poller = null, generation = 0, activeURL = '', expiryTimer = null;
    var acknowledgement = confirmForm.elements.acknowledge_partial;
    function times() {
      document.querySelectorAll('[data-retention-time]').forEach(function (node) {
        var date = new Date(node.dateTime);
        if (!isNaN(date)) cfg.formatTime(node, date);
      });
    }
    function stopObservation() {
      generation++;
      if (poller) poller.stop();
      poller = null;
      clearTimeout(expiryTimer);
    }
    function clearDetails() {
      if (!details) return;
      details.hidden = true;
      details.open = false;
      detailsList.replaceChildren();
      detailsNotice.textContent = '';
    }
    function clearEstimate() {
      stopObservation(); activeURL = '';
      panel.hidden = true;
      countsList.hidden = true;
      countsList.replaceChildren();
      notice.hidden = true;
      clearDetails();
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
      status.textContent = cfg.checkingText;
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
            if (details) { details.hidden = true; detailsList.replaceChildren(); detailsNotice.textContent = ''; }
            status.textContent = data.state === 'unavailable' ? 'This estimate is no longer available to your account.' :
              ['expired', 'stale', 'canceled'].includes(data.state) ? 'This estimate expired or its policy context changed. Prepare a new estimate.' :
              ['scheduled', 'activated'].includes(data.state) ? 'This estimate has already been confirmed.' : cfg.checkingText;
            return;
          }
          cfg.renderReady(data, {
            status: status, countsList: countsList, notice: notice,
            details: details, detailsList: detailsList, detailsNotice: detailsNotice,
            acknowledgement: acknowledgement, appendRows: appendRows
          });
          confirmForm.elements.impact_id.value = data.id;
          confirmForm.elements.retention_version.value = data.retention_version;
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
  }
  window.TrellumRetentionObserve = bind;
  bind({
    formId: 'chatRetentionForm', panelId: 'retentionImpact', confirmFormId: 'retentionConfirmForm',
    cancelFormId: 'retentionCancelForm', statusId: 'retentionImpactStatus',
    countsId: 'retentionImpactCounts', noticeId: 'retentionImpactNotice',
    checkingText: 'Checking which inactive chats may be affected…',
    formatTime: function (node, date) { node.textContent = date.toLocaleString() + ' (local); ' + date.toUTCString(); },
    renderReady: function (data, els) {
      var counts = data.summary, effective = new Date(data.effective_at);
      els.status.textContent = 'Proposed inactivity window: ' + data.effective_days + ' days' +
        (data.proposed_days === null ? ' (inherits the operator policy)' : '') +
        '. Current window: ' + (data.old_days ? data.old_days + ' days' : 'off') + '. Chats checked: ' + data.examined + '.';
      els.appendRows(els.countsList, [
        [counts.would_delete_chat, 'Chats that may be deleted, including their unkept work'],
        [counts.clear_transcript_keep_work, 'Chats that may lose old messages while keeping saved work'],
        [counts.preserve_or_defer, 'Chats deferred because work is active or its outcome is uncertain'],
        [counts.preserve_kept_shell, 'Chats with kept work and no messages to remove']
      ]);
      els.countsList.hidden = false;
      var storageNotice = 'Storage size is unknown; no disk-space estimate is available. ';
      if (counts.known_byte_sessions > 0) {
        var bytes = counts.known_logical_bytes;
        var unit = bytes >= 1048576 ? ' MiB' : bytes >= 1024 ? ' KiB' : ' bytes';
        var size = bytes / (bytes >= 1048576 ? 1048576 : bytes >= 1024 ? 1024 : 1);
        storageNotice = 'Measured chat storage: ' + size.toLocaleString(undefined, {maximumFractionDigits: 1}) + unit +
          ' across ' + counts.known_byte_sessions + ' checked chat' + (counts.known_byte_sessions === 1 ? '' : 's') + '. ' +
          (counts.unknown_byte_sessions ? 'Storage is still unknown for ' + counts.unknown_byte_sessions + ' checked chat' + (counts.unknown_byte_sessions === 1 ? '' : 's') + '. ' : '') +
          'This includes messages and recovery records, not report files or disk space that cleanup will free. ';
      }
      els.notice.textContent = (data.partial ? 'Only part of the history was checked; additional eligible chats may be affected. ' : 'These are estimates. Cleanup checks each chat again before changing it. ') +
        storageNotice + 'Starts no earlier than ' + effective.toLocaleString() + ' (local); ' + effective.toUTCString() + '. Confirmation schedules the change; it does not delete chats.';
      els.notice.hidden = false;
    }
  });
})();
