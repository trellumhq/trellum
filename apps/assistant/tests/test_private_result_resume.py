"""Exact report continuation acknowledgement and preparation admission fences."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from django.db import connection, connections

from apps.assistant import llm, private_runs, turns, work, preview_process
from apps.assistant.models import AssistantSession
from apps.assistant.preview_models import PreviewPreparation, PreviewReservation
from apps.assistant.private_run_models import PrivateRunContinuation
from apps.assistant.tests.test_private_results_browser import _start
from apps.assistant.tests.test_private_authoring import box  # noqa: F401
from apps.assistant.tests.test_analysis_controller import backend  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import installed_package, trusted_install, fast_renderer  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


def ready(box, backend):
    accepted = _start(box, backend, kind='report')
    assert turns.claim(box.session, 300)
    return accepted


def resume(box, accepted):
    return private_runs.resume(box.session, actor=box.actor, studio=box.studio,
        run_uuid=accepted['run_id'], provider_identity=llm._connection_identity(llm.LLMConfig.for_org(box.studio.org)))


def test_atomic_report_preparation_exact_ack_and_lost_response(box, backend, fast_renderer, monkeypatch):
    accepted = ready(box, backend)
    original = preview_process.installation
    def installed():
        assert not connection.in_atomic_block
        return original()
    monkeypatch.setattr(preview_process, 'installation', installed)
    assert resume(box, accepted)
    job = PreviewPreparation.objects.get()
    assert job.idempotency_key == 'chat-run:' + accepted['run_id']
    assert job.state == 'accepted' and PreviewReservation.objects.count() == 1
    box.session.refresh_from_db()
    row = next(e['private_result'] for e in box.session.transcript if e.get('private_result'))
    assert row['preparation'] == str(job.pk) and row['kind'] == 'report'
    assert not any(k in json.dumps(box.session.state) for k in ('<html', 'srcdoc'))
    with pytest.raises(work.WorkError): resume(box, accepted)
    assert PreviewPreparation.objects.count() == 1
    assert PrivateRunContinuation.objects.get().consumed


def test_unavailable_preparation_is_persisted_and_not_automatically_replayed(box, backend, monkeypatch):
    accepted = ready(box, backend)
    monkeypatch.setattr(preview_process, 'installation', Mock(side_effect=preview_process.PreviewUnavailable('Unavailable')))
    assert resume(box, accepted)
    descriptor = next(e['private_result'] for e in box.session.transcript if e.get('private_result'))
    assert descriptor['status'] == 'preview_unavailable' and 'preparation' not in descriptor
    assert not PreviewPreparation.objects.exists()
    with pytest.raises(work.WorkError): resume(box, accepted)
    assert not PreviewPreparation.objects.exists()


def test_ack_failure_rolls_back_preparation_and_consumption(box, backend, fast_renderer, monkeypatch):
    accepted = ready(box, backend)
    checkpoint = turns.checkpoint
    monkeypatch.setattr(turns, 'checkpoint', Mock(side_effect=RuntimeError('lost before commit')))
    with pytest.raises(RuntimeError): resume(box, accepted)
    assert not PreviewPreparation.objects.exists() and not PreviewReservation.objects.exists()
    assert not PrivateRunContinuation.objects.get().consumed
    monkeypatch.setattr(turns, 'checkpoint', checkpoint)
    box.session.refresh_from_db()
    assert resume(box, accepted)
    assert PreviewPreparation.objects.count() == 1


@pytest.mark.heavy
def test_concurrent_report_resumes_admit_one_preparation(box, backend, fast_renderer):
    accepted = ready(box, backend)
    token = box.session._turn_token
    def attempt(_):
        local = copy.copy(box)
        try:
            local.session = AssistantSession.objects.get(pk=box.session.pk)
            local.session._turn_token = token
            return resume(local, accepted)
        except work.WorkError:
            return False
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == [False, True]
    assert PreviewPreparation.objects.count() == PreviewReservation.objects.count() == 1
