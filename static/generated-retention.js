/* Generated-data retention configuration for the shared retention poller. */
(function () {
  'use strict';
  if (!window.TrellumRetentionObserve) return;
  window.TrellumRetentionObserve({
    formId: 'generatedRetentionForm', panelId: 'generatedImpact', confirmFormId: 'generatedConfirmForm',
    cancelFormId: 'generatedCancelForm', statusId: 'generatedImpactStatus',
    countsId: 'generatedImpactCounts', noticeId: 'generatedImpactNotice',
    detailsId: 'generatedImpactDetails', detailsCountsId: 'generatedImpactDetailsCounts',
    detailsNoticeId: 'generatedImpactDetailsNotice',
    checkingText: 'Checking which generated results may be affected…',
    formatTime: function (node, date) { node.textContent = date.toLocaleString() + ' (your time)'; node.title = date.toUTCString(); },
    renderReady: function (data, els) {
      var counts = data.summary, effective = new Date(data.effective_at);
      els.status.textContent = 'New retention: ' + data.effective_days + ' days' +
        (data.proposed_days === null ? ' (inherits the operator policy)' : '') +
        '. Current retention: ' + (data.old_days ? data.old_days + ' days' : 'off') + '.';
      els.appendRows(els.countsList, [
        [counts.report_generations, 'Published report results'],
        [counts.private_families, 'Private result sets'],
        [counts.query_results, 'Query results'],
        [counts.kept_previews, 'Kept previews included']
      ]);
      els.countsList.hidden = false;
      els.notice.textContent = (data.partial ? 'This estimate is incomplete; more results may be affected. ' : 'These are estimates; more results may qualify by the start date. ') +
        'Starts no earlier than ' + effective.toLocaleString() + ' (your time). Active work is protected. Nothing is deleted when you confirm.';
      els.notice.hidden = false;
      els.appendRows(els.detailsList, [
        [data.examined, 'Results checked'],
        [counts.unknown_age, 'Unknown age; cleanup deferred'],
        [counts.unknown_bytes, 'Size unavailable'],
        [counts.unknown_reconstruction, 'Regeneration inputs not verified'],
        [counts.known_deferred, 'Active or reserved work; cleanup deferred'],
        [counts.protection_not_evaluated, 'Other protection checks still required']
      ]);
      els.detailsNotice.textContent = 'Known stored result bytes: ' + (counts.known_logical_bytes || 0) +
        '. Unknown sizes are excluded. Counts overlap and do not predict exact disk space freed. Cleanup checks each result again. Start time in UTC: ' + effective.toUTCString() + '.';
      els.details.hidden = false;
      els.acknowledgement.checked = false;
    }
  });
})();
