"""Metadata-first PostgreSQL authority and typed private normalization."""

# Imported pytest fixtures are intentionally shadowed by fixture parameters.
# ruff: noqa: F811
import base64

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection

from apps.assistant import analysis_results as service
from apps.assistant import work
from apps.assistant.analysis_models import AnalysisCandidate, AnalysisExecutionReceipt
from apps.assistant.models import AgentRun, AssistantSession
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
from apps.assistant.tests.test_private_work import ctx, succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.core.crypto import EncryptedJSONField
from apps.orgs.models import OrgMembership
from trellum.analysis_results import export_analysis_result

pytestmark = pytest.mark.django_db
PAYLOAD = export_analysis_result(
    [{'label': 'Observation', 'columns': ['v'], 'rows': [[True], [2], [None]]}]
)


def candidate(context, *, payload=PAYLOAD, pins=()):
    result = synthetic_candidate(context, value=payload, source_query_ids=pins)
    # The common fixture synthesizes report runs; SQL models a trusted analysis
    # completion without dispatching an executor or relaxing application writes.
    with connection.cursor() as cursor:
        cursor.execute(
            'UPDATE assistant_agentrun SET kind=%s WHERE id=%s', ['analysis', result[2].run_id]
        )
    return result


def forbid_decrypt(monkeypatch):
    original = EncryptedJSONField.from_db_value

    def guarded(self, value, expression, connection):
        if self.model is AnalysisCandidate:
            pytest.fail('candidate decrypted before authority/binding checks')
        return original(self, value, expression, connection)

    monkeypatch.setattr(EncryptedJSONField, 'from_db_value', guarded)


def test_normalized_identity_and_historical_revision(ctx):
    item, revision, row = candidate(ctx)
    work.append_revision(
        item, parent_revision=revision, files=[{'path': 'analysis.py', 'content': '# later'}], **ctx
    )
    result = service.read_result(row, **ctx)
    assert result['data']['tables'][0]['rows'] == [[True], [2], [None]]
    assert result['identity']['revision'] == str(revision.pk)
    assert result['identity']['user'] == str(ctx['actor'].pk)
    assert 'content' not in result and row.state == 'candidate_unservable'


def test_cross_context_before_decrypt(ctx, member, other_studio, superuser, monkeypatch):
    _, _, row = candidate(ctx)
    forbid_decrypt(monkeypatch)
    other_chat = AssistantSession.objects.create(
        user=ctx['actor'], studio=ctx['studio'], org=ctx['studio'].org
    )
    for change in (
        {'actor': member},
        {'actor': superuser},
        {'studio': other_studio},
        {'session': other_chat},
    ):
        with pytest.raises(PermissionDenied, match=service.ERROR):
            service.read_result(row, **(ctx | change))


@pytest.mark.parametrize(
    'change',
    [
        'cancel',
        'erase',
        'membership',
        'inactive',
        'report',
        'size',
        'hash',
        'receipt',
        'revision',
        'request',
        'quarantine',
        'manifest',
    ],
)
def test_predecrypt_fences(ctx, monkeypatch, change):
    item, _, row = candidate(ctx)
    with connection.cursor() as cursor:
        if change == 'cancel':
            cursor.execute(
                'UPDATE assistant_agentrun SET cancel_requested=true WHERE id=%s', [row.run_id]
            )
        elif change == 'report':
            cursor.execute(
                'UPDATE assistant_agentrun SET kind=%s WHERE id=%s', ['report', row.run_id]
            )
        elif change == 'size':
            cursor.execute(
                'UPDATE assistant_analysiscandidate SET byte_count=65537 WHERE id=%s', [row.pk]
            )
        elif change == 'hash':
            cursor.execute(
                'UPDATE assistant_analysiscandidate SET input_hash=%s WHERE id=%s',
                ['f' * 64, row.pk],
            )
        elif change == 'request':
            cursor.execute(
                'UPDATE assistant_analysiscandidate SET request_sha256=%s WHERE id=%s',
                ['f' * 64, row.pk],
            )
        elif change == 'quarantine':
            cursor.execute(
                'UPDATE assistant_analysiscandidate SET quarantine_sha256=%s WHERE id=%s',
                ['f' * 64, row.pk],
            )
        elif change == 'manifest':
            cursor.execute(
                'UPDATE assistant_analysiscandidate SET manifest=%s WHERE id=%s', ['null', row.pk]
            )
        elif change == 'revision':
            _, other = work.create_work(
                files=[{'path': 'analysis.py', 'content': '# other'}], **ctx
            )
            cursor.execute(
                'UPDATE assistant_analysiscandidate SET revision_id=%s WHERE id=%s',
                [other.pk, row.pk],
            )
    if change == 'receipt':
        AnalysisExecutionReceipt.objects.filter(pk=row.run_id).update(receipt={})
    elif change == 'erase':
        work.discard_work(item, **ctx)
    elif change == 'membership':
        OrgMembership.objects.filter(user=ctx['actor']).delete()
    elif change == 'inactive':
        type(ctx['actor']).objects.filter(pk=ctx['actor'].pk).update(is_active=False)
    forbid_decrypt(monkeypatch)
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **ctx)


def test_output_hash_tamper(ctx):
    _, _, row = candidate(ctx)
    # Use the field's normal encryption prep, bypassing immutable application
    # writes only to simulate storage corruption.
    field = AnalysisCandidate._meta.get_field('content')
    value = field.get_db_prep_save([base64.b64encode(b'forged').decode()], connection)
    with connection.cursor() as cursor:
        cursor.execute(
            'UPDATE assistant_analysiscandidate SET content=%s WHERE id=%s', [value, row.pk]
        )
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **ctx)


@pytest.mark.parametrize('event', ['membership', 'cancel', 'erase', 'receipt'])
def test_authority_rechecked_after_validation(ctx, monkeypatch, event):
    item, _, row = candidate(ctx)
    validate = service.validate_analysis_result

    def revoke(payload):
        result = validate(payload)
        if event == 'membership':
            OrgMembership.objects.filter(user=ctx['actor']).delete()
        elif event == 'cancel':
            AgentRun.objects.filter(pk=row.run_id).update(cancel_requested=True)
        elif event == 'erase':
            work.discard_work(item, **ctx)
        else:
            AnalysisExecutionReceipt.objects.filter(pk=row.run_id).update(receipt={})
        return result

    monkeypatch.setattr(service, 'validate_analysis_result', revoke)
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **ctx)


@pytest.mark.parametrize('during', [False, True])
@pytest.mark.parametrize('revoke', ['grant', 'query', 'policy', 'report'])
def test_inherited_dependencies(source_context, report_row, monkeypatch, during, revoke):
    studio, actor, session, grant = source_context
    context = dict(studio=studio, actor=actor, session=session)
    query = succeeded_query(context, grant)
    from apps.assistant.authoring_access import report_pin

    # Include a trusted inherited report dependency alongside a mounted query.
    item, revision = work.create_work(
        files=[{'path': 'analysis.py', 'content': '# synthetic'}],
        source_query_ids=[str(query.pk)],
        dependencies=[report_pin(report_row)],
        **context,
    )
    _, _, row = synthetic_candidate(context, value=PAYLOAD, revision=revision)
    with connection.cursor() as cursor:
        cursor.execute(
            'UPDATE assistant_agentrun SET kind=%s WHERE id=%s', ['analysis', row.run_id]
        )

    def invalidate():
        if revoke == 'grant':
            grant.users.clear()
        elif revoke == 'query':
            query.delete()
        elif revoke == 'policy':
            type(grant).objects.filter(pk=grant.pk).update(revision=grant.revision + 1)
        else:
            type(report_row).objects.filter(pk=report_row.pk).update(
                present_in_scan=False, archived_in_scan=False
            )

    if during:
        validate = service.validate_analysis_result

        def changed(payload):
            result = validate(payload)
            invalidate()
            return result

        monkeypatch.setattr(service, 'validate_analysis_result', changed)
    else:
        invalidate()
        forbid_decrypt(monkeypatch)
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **context)


def test_report_and_untyped_guest_rejected(ctx, monkeypatch):
    _, _, report = synthetic_candidate(ctx, value=PAYLOAD)
    forbid_decrypt(monkeypatch)
    with pytest.raises(PermissionDenied):
        service.read_result(report, **ctx)


@pytest.mark.parametrize('payload', [b'{"identity":"admin"}', b'[]', b'not json'])
def test_invalid_guest_fixed_error(ctx, payload):
    _, _, row = candidate(ctx, payload=payload)
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **ctx)


@pytest.mark.parametrize(
    'field,value',
    [
        ('phase', 'running'),
        ('exit_code', True),
        ('exit_code', 1),
        ('request_sha256', 'f' * 64),
        ('content_hash', 'f' * 64),
        ('stop_requested_at', None),
        ('mutations', []),
        ('input_revision', '00000000-0000-0000-0000-000000000000'),
    ],
)
def test_forged_receipt_rejected_before_decrypt(ctx, monkeypatch, field, value):
    _, _, row = candidate(ctx)
    record = AnalysisExecutionReceipt.objects.get(pk=row.run_id)
    receipt = dict(record.receipt)
    receipt[field] = value
    AnalysisExecutionReceipt.objects.filter(pk=row.run_id).update(receipt=receipt)
    forbid_decrypt(monkeypatch)
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **ctx)


def test_corrupt_encryption_is_fixed_error(ctx):
    _, _, row = candidate(ctx)
    with connection.cursor() as cursor:
        cursor.execute(
            'UPDATE assistant_analysiscandidate SET content=%s WHERE id=%s',
            ['enc$1$invalid', row.pk],
        )
    with pytest.raises(PermissionDenied, match=service.ERROR):
        service.read_result(row, **ctx)
