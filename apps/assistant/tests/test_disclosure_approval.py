"""Versioned disclosure intent is independent of legacy file-read consent."""
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.utils import timezone

from apps.assistant import disclosure_approval as approval, source_review as reviews, work
from apps.assistant.models import PublicationDisclosureIntent, SourceDisclosureConfirmation
from apps.assistant.tests.test_source_review import setup_review, create, FILES  # noqa: F401
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.storage_models import ChatStorageRecord
from apps.studios.models import StudioRepo

pytestmark = pytest.mark.django_db
BROWSER = None


@pytest.fixture(autouse=True)
def browser_session(setup_review, login):
    global BROWSER
    BROWSER = login(setup_review[0]['actor']).session.session_key


def ready(setup_review):
    row = create(setup_review)
    ctx = setup_review[0]
    return ctx, row, approval.summary(row.pk, browser=BROWSER, **ctx)


def approve(ctx, row, summary, **changes):
    args = dict(identity=uuid.uuid4(), token=summary['approval_token'], acknowledged=True,
                policy=approval.POLICY, browser=BROWSER)
    args.update(changes)
    return approval.approve(row.pk, **args, **ctx)


def test_zero_file_opens_atomic_idempotent_lost_response_and_no_dispatch(setup_review):
    ctx, row, summary = ready(setup_review)
    identity = uuid.uuid4()
    with patch('apps.assistant.review_views.file_text', side_effect=AssertionError('No file opens')), \
         patch('apps.assistant.publisher.run_once', side_effect=AssertionError('No Git')), \
         patch('apps.assistant.native_activation.admit', side_effect=AssertionError('No activation')):
        first = approve(ctx, row, summary, identity=identity)
        # A response lost after commit can be recovered without repeating effects.
        assert approval.current(identity, browser=BROWSER, **ctx).pk == identity
        assert approve(ctx, row, summary, identity=identity).pk == first.pk
    assert PublicationDisclosureIntent.objects.count() == 1
    assert not SourceDisclosureConfirmation.objects.exists()
    assert not reviews.read_review(row, **ctx)['confirmed']
    assert not summary['dispatch_available']
    assert 'source' not in summary and 'files' not in summary
    record = ChatStorageRecord.objects.get(kind='publicationdisclosureintent', identity=str(identity))
    assert record.logical_bytes > 512
    from apps.assistant.storage_models import ChatStorageReservation
    assert not ChatStorageReservation.objects.filter(call_id__startswith='disclosure-approval:').exists()
    approval.cancel(identity, **ctx)
    assert not PublicationDisclosureIntent.objects.exists()
    assert not ChatStorageRecord.objects.filter(pk=record.pk).exists()
    assert work.read_revision(row.work_id, row.revision_id, **ctx)['files'] == sorted(FILES, key=lambda f: f['path'])


@pytest.mark.parametrize('change', ['policy', 'acknowledged', 'token', 'browser', 'legacy', 'version'])
def test_rejects_wrong_policy_ack_browser_and_token(setup_review, change):
    ctx, row, summary = ready(setup_review)
    args = {}
    if change == 'policy': args['policy'] = 'legacy'
    if change == 'acknowledged': args['acknowledged'] = 1
    if change == 'token': args['token'] = summary['approval_token'] + 'x'
    if change == 'browser': args['browser'] = 'other-browser'
    if change == 'legacy': args['token'] = signing.dumps({'id': str(row.pk), 'digest': row.digest}, salt='assistant.exact-source-review.v1')
    if change == 'version':
        payload = signing.loads(summary['approval_token'], salt=approval.SALT)
        payload['policy'] = 'future-v2'
        args['token'] = signing.dumps(payload, salt=approval.SALT)
    with pytest.raises((PermissionDenied, work.WorkError)):
        approve(ctx, row, summary, **args)
    assert not PublicationDisclosureIntent.objects.exists()


@pytest.mark.parametrize('change', ['destination', 'source', 'authority', 'expiry', 'review_erasure', 'token_expiry'])
def test_fresh_validation_fences_approval_and_recovery(setup_review, change):
    ctx, row, summary = ready(setup_review)
    identity = approve(ctx, row, summary).pk
    if change == 'destination': StudioRepo.objects.filter(pk=setup_review[1].pk).update(branch='changed')
    if change == 'source': work.append_revision(setup_review[2], parent_revision=setup_review[3], files=FILES, **ctx)
    if change == 'authority':
        from apps.orgs.models import OrgAssistantConfig
        OrgAssistantConfig.objects.filter(org=ctx['studio'].org).update(actions_enabled=False)
    if change == 'expiry':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_publicationdisclosureintent SET expires_at=%s WHERE id=%s', [timezone.now() - timedelta(seconds=1), identity])
    if change == 'review_erasure': reviews.cancel_review(row.pk, **ctx)
    if change == 'token_expiry':
        with patch('django.core.signing.time.time', return_value=__import__('time').time() + 1000):
            with pytest.raises(PermissionDenied): approve(ctx, row, summary)
        return
    with pytest.raises((PermissionDenied, work.WorkError)):
        approval.current(identity, browser=BROWSER, **ctx)
    if change != 'expiry':
        with pytest.raises((PermissionDenied, work.WorkError)):
            approve(ctx, row, summary)


def test_legacy_confirmation_retains_distinct_meaning(setup_review):
    ctx, row, summary = ready(setup_review)
    reviews.confirm_disclosure(row, displayed_digest=row.digest, **ctx)
    old = SourceDisclosureConfirmation.objects.get(review=row).binding
    assert reviews.read_review(row, **ctx)['confirmed']
    approve(ctx, row, summary)
    assert SourceDisclosureConfirmation.objects.get(review=row).binding == old
    assert reviews.read_review(row, **ctx)['confirmed']


def test_failed_acknowledgement_rolls_back_both_intent_and_accounting(setup_review):
    ctx, row, summary = ready(setup_review)
    with patch.object(approval, 'audit_system', return_value=None):
        with pytest.raises(work.WorkError): approve(ctx, row, summary)
    assert not PublicationDisclosureIntent.objects.exists()
    assert not ChatStorageRecord.objects.filter(kind='publicationdisclosureintent').exists()


def test_actor_chat_and_operation_swap_rejected(setup_review, member, login):
    from apps.assistant.models import AssistantSession
    ctx, row, summary = ready(setup_review)
    identity = approve(ctx, row, summary).pk
    with pytest.raises(PermissionDenied):
        approval.current(identity, browser=BROWSER, **(ctx | {'actor': member}))
    other = AssistantSession.objects.create(user=ctx['actor'], org=ctx['studio'].org, studio=ctx['studio'])
    with pytest.raises(PermissionDenied):
        approval.current(identity, browser=BROWSER, **(ctx | {'session': other}))
    other_session = login(ctx['actor']).session
    other_session.cycle_key()
    other_browser = other_session.session_key
    other_summary = approval.summary(row.pk, browser=other_browser, **ctx)
    with pytest.raises(PermissionDenied):
        approve(ctx, row, other_summary, identity=identity, browser=other_browser)


def test_review_cascade_removes_logical_bytes(setup_review):
    ctx, row, summary = ready(setup_review)
    intent = approve(ctx, row, summary)
    reviews.cancel_review(row.pk, **ctx)
    assert not PublicationDisclosureIntent.objects.exists()
    assert not ChatStorageRecord.objects.filter(kind='publicationdisclosureintent', identity=str(intent.pk)).exists()


def test_logout_and_impersonation_reject_current_session(setup_review, login, superuser):
    from apps.core.impersonation import SESSION_OPERATOR_ID
    ctx, row, summary = ready(setup_review)
    identity = approve(ctx, row, summary).pk
    from django.contrib.sessions.models import Session
    Session.objects.filter(session_key=BROWSER).delete()
    with pytest.raises(PermissionDenied): approval.current(identity, browser=BROWSER, **ctx)
    client = login(ctx['actor'])
    session = client.session
    session[SESSION_OPERATOR_ID] = superuser.pk
    session.save()
    with pytest.raises(PermissionDenied): approval.summary(row.pk, browser=session.session_key, **ctx)
