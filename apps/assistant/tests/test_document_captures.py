"""Workspace evidence capture admission, Pillow canonicalization, RBAC, binding, and expiry."""
from __future__ import annotations

import base64
from datetime import timedelta
import io
import json
import uuid

from PIL import Image, PngImagePlugin
import pytest
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.test import Client
from django.utils import timezone

from apps.assistant import document_captures, private_preview as preview, work
from apps.assistant.document_models import RevisionCapture, WorkspaceCapture
from apps.assistant.models import AssistantSession
from apps.assistant.payload_tombstones import GeneratedDataExpired
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    synthetic_candidate,
    trusted_install,
)
from apps.assistant.tests.test_private_work import ctx, succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.core import roles
from apps.orgs.models import OrgMembership
from apps.reports.models import Report

pytestmark = pytest.mark.django_db


def _png_with_metadata(color: str = 'navy') -> bytes:
    buf = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text('SecretNote', 'should-be-stripped')
    Image.new('RGB', (20, 14), color).save(buf, format='PNG', pnginfo=info)
    return buf.getvalue()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _client_for(user):
    c = Client()
    c.force_login(user)
    c.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    c.defaults['HTTP_X_TRELLUM_CHAT_ACTOR'] = str(user.pk)
    return c


def test_live_report_and_import_canonicalize_strip_metadata_and_deliver(ctx):
    report = Report.objects.create(studio=ctx['studio'], slug='revenue', name='Revenue Summary')
    url = f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{ctx['session'].pk}/captures"
    client = _client_for(ctx['actor'])

    op1 = str(uuid.uuid4())
    resp = client.post(
        url,
        data=json.dumps({
            'operation_uuid': op1,
            'origin': 'live_report',
            'stem_hint': 'monthly_rev',
            'label': 'Monthly Revenue',
            'note': '  Highlight\x00 September peak\nwith EMEA filter  ',
            'payload': {
                'report_slug': report.slug,
                'component_id': 'fw_c1',
                'component_title': 'Revenue by Month',
                'png_base64': _b64(_png_with_metadata()),
                'filters': {'region': ['EMEA']},
                'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert resp.status_code == 202, resp.content
    cap1_id = resp.json()['id']
    assert resp.json()['state'] == 'accepted'
    assert resp.json()['note'] == 'Highlight September peak\nwith EMEA filter'
    assert document_captures.run_once() is True

    detail = client.get(f'{url}/{cap1_id}')
    assert detail.status_code == 200
    data1 = detail.json()
    assert data1['state'] == 'ready'
    assert data1['note'] == 'Highlight September peak\nwith EMEA filter'
    assert data1['provenance_summary']['badge'] == 'Live report'
    assert data1['provenance_summary']['report_slug'] == 'revenue'
    assert data1['image_url']

    img_resp = client.get(data1['image_url'])
    assert img_resp.status_code == 200 and img_resp['Content-Type'] == 'image/png'
    reopened = Image.open(io.BytesIO(img_resp.content))
    assert 'SecretNote' not in reopened.info

    # Idempotent replay matches exact row including same note
    replay = client.post(
        url,
        data=json.dumps({
            'operation_uuid': op1,
            'origin': 'live_report',
            'stem_hint': 'monthly_rev',
            'label': 'Monthly Revenue',
            'note': 'Highlight September peak\nwith EMEA filter',
            'payload': {
                'report_slug': report.slug,
                'component_id': 'fw_c1',
                'component_title': 'Revenue by Month',
                'png_base64': _b64(_png_with_metadata()),
                'filters': {'region': ['EMEA']},
                'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert replay.status_code == 200 and replay.json()['id'] == cap1_id

    # Same UUID with a different note is an idempotency conflict
    diff_note_conflict = client.post(
        url,
        data=json.dumps({
            'operation_uuid': op1,
            'origin': 'live_report',
            'note': 'Different instruction',
            'payload': {
                'report_slug': report.slug,
                'component_id': 'fw_c1',
                'component_title': 'Revenue by Month',
                'png_base64': _b64(_png_with_metadata()),
                'filters': {'region': ['EMEA']},
                'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert diff_note_conflict.status_code == 409

    # Idempotency conflict with different payload rejected
    conflict = client.post(
        url,
        data=json.dumps({
            'operation_uuid': op1,
            'origin': 'live_report',
            'payload': {
                'report_slug': report.slug,
                'component_id': 'fw_other',
                'component_title': 'Other Chart',
                'png_base64': _b64(_png_with_metadata('green')),
                'filters': {},
                'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert conflict.status_code == 409

    # Import origin marks user_supplied provenance
    imp = client.post(
        url,
        data=json.dumps({
            'operation_uuid': str(uuid.uuid4()),
            'origin': 'import',
            'payload': {
                'format': 'trellum-analysis-capture',
                'version': 1,
                'image': {'mime_type': 'image/png', 'data_base64': _b64(_png_with_metadata('teal'))},
                'source': {
                    'report_slug': report.slug,
                    'report_name': 'Revenue Summary',
                    'url': None,
                    'component_id': 'fw_c2',
                    'component_title': 'Margin Split',
                    'captured_at': '2026-10-08T11:00:00Z',
                    'source_built_at': None,
                    'filters': {'segment': 'Enterprise'},
                },
            },
        }),
        content_type='application/json',
    )
    assert imp.status_code == 202
    assert document_captures.run_once() is True
    cap2 = client.get(f"{url}/{imp.json()['id']}").json()
    assert cap2['state'] == 'ready'
    assert cap2['provenance_summary']['user_supplied'] is True
    assert cap2['provenance_summary']['badge'] == 'Imported · user supplied'

    listing = client.get(url)
    assert listing.status_code == 200 and len(listing.json()['captures']) == 2
    assert listing.json()['captures'][0]['note'] == 'Highlight September peak\nwith EMEA filter'
    assert listing.json()['captures'][1]['note'] == ''

    from apps.assistant import authoring_tools
    from apps.assistant.tests.test_private_authoring import make_box
    from apps.orgs.models import OrgAssistantConfig

    OrgAssistantConfig.objects.update_or_create(
        org=ctx['studio'].org,
        defaults={'enabled': True},
    )
    box = make_box(ctx['studio'], ctx['actor'], session=ctx['session'])
    listed = json.loads(authoring_tools.execute(box, 'list_workspace_captures', {}))
    assert listed['count'] == 2
    assert listed['captures'][0]['note'] == 'Highlight September peak\nwith EMEA filter'

    long_note = 'X' * (document_captures.MAX_NOTE_LEN + 250)
    capped, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        note=long_note,
        raw_payload={
            'report_slug': report.slug,
            'component_id': 'fw_c3',
            'component_title': 'Long Note Chart',
            'png_base64': _b64(_png_with_metadata('purple')),
            'filters': {},
            'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert len(capped.origin_facts['note']) == document_captures.MAX_NOTE_LEN
    with pytest.raises(work.WorkError):
        document_captures.admit(
            **ctx,
            operation_uuid=str(uuid.uuid4()),
            origin='live_report',
            note=['invalid'],
            raw_payload={
                'report_slug': report.slug,
                'component_id': 'fw_c4',
                'component_title': 'Bad Note Chart',
                'png_base64': _b64(_png_with_metadata('purple')),
                'filters': {},
                'captured_at': '2026-10-07T10:00:00Z',
            },
        )


def test_private_chart_capture_preserves_filters_and_enforces_authority(ctx, fast_renderer):
    source_work, revision, candidate = synthetic_candidate(ctx)
    job = preview.admit(candidate, idempotency_key='cap-preview', **ctx)
    assert preview.run_once()
    job.refresh_from_db()
    assert job.state == 'ready'
    delivered = preview.deliver(job.pk, **ctx)

    row, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='private_chart',
        note='Focus on weekend recovery drop',
        raw_payload={
            'work_id': str(source_work.pk),
            'revision_id': str(revision.pk),
            'preview_id': delivered['id'],
            'component_id': 'fw_chart_1',
            'component_title': 'Daily Revenue',
            'filters': {'group': ['A'], 'day': ['2026-01-01', '2026-01-02']},
            'captured_at': '2026-10-07T12:00:00Z',
            'png_base64': _b64(_png_with_metadata()),
        },
    )
    assert document_captures.run_once() is True
    row.refresh_from_db()
    assert row.state == 'ready'
    sidecar = json.loads(row.payload['sidecar_json'])
    assert sidecar['filters'] == {'group': ['A'], 'day': ['2026-01-01', '2026-01-02']}
    assert row.origin_facts['verified_origin'] == 'private_chart'
    assert row.origin_facts['note'] == 'Focus on weekend recovery drop'


def test_validation_rbac_bound_delete_protection_and_expiry(ctx, viewer, member, other_studio):
    Report.objects.create(studio=other_studio, slug='cross-studio', name='Cross Studio')
    Report.objects.create(studio=ctx['studio'], slug='rev', name='Rev')
    url = f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{ctx['session'].pk}/captures"

    # Viewer and another org member cannot admit captures
    viewer_client = _client_for(viewer)
    r_view = viewer_client.post(
        url,
        data=json.dumps({
            'operation_uuid': str(uuid.uuid4()),
            'origin': 'live_report',
            'payload': {
                'report_slug': 'rev', 'component_id': 'c1', 'component_title': 'C',
                'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert r_view.status_code == 403

    member_client = _client_for(member)
    assert member_client.get(url).status_code in (403, 404)

    # Cross-studio report_slug rejected
    with pytest.raises((PermissionDenied, work.WorkError)):
        document_captures.admit(
            **ctx,
            operation_uuid=str(uuid.uuid4()),
            origin='live_report',
            raw_payload={
                'report_slug': 'cross-studio', 'component_id': 'c1', 'component_title': 'C',
                'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
            },
        )

    # List instead of dict filters rejected
    with pytest.raises(work.WorkError):
        document_captures.admit(
            **ctx,
            operation_uuid=str(uuid.uuid4()),
            origin='live_report',
            raw_payload={
                'report_slug': 'rev', 'component_id': 'c1', 'component_title': 'C',
                'png_base64': _b64(_png_with_metadata()), 'filters': ['bad'], 'captured_at': '2026-10-07T10:00:00Z',
            },
        )

    # Non-PNG bytes rejected
    with pytest.raises(work.WorkError):
        document_captures.admit(
            **ctx,
            operation_uuid=str(uuid.uuid4()),
            origin='live_report',
            raw_payload={
                'report_slug': 'rev', 'component_id': 'c1', 'component_title': 'C',
                'png_base64': _b64(b'<html>not png</html>'), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
            },
        )

    # Unbound delete succeeds; bound delete blocked
    c_unbound, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        raw_payload={
            'report_slug': 'rev', 'component_id': 'c1', 'component_title': 'Unbound',
            'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    c_bound, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        raw_payload={
            'report_slug': 'rev', 'component_id': 'c2', 'component_title': 'Bound',
            'png_base64': _b64(_png_with_metadata('red')), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert document_captures.run_once() and document_captures.run_once()
    author_client = _client_for(ctx['actor'])
    assert author_client.delete(f'{url}/{c_unbound.pk}').status_code == 200
    assert not WorkspaceCapture.objects.filter(pk=c_unbound.pk).exists()

    w, rev = work.create_work(
        files=[
            {'path': 'reports/rev-note/report.yaml', 'content': 'kind: analysis\nslug: rev-note\nname: Rev Note\n'},
            {'path': 'reports/rev-note/content.md', 'content': '![Chart](evidence/bound.png)\n'},
        ],
        captures=[(c_bound.pk, 'bound')],
        **ctx,
    )
    assert RevisionCapture.objects.filter(revision=rev, capture=c_bound).exists()
    del_bound = author_client.delete(f'{url}/{c_bound.pk}')
    assert del_bound.status_code == 409

    # Expiry tombstone returns 409 on image delivery
    with transaction.atomic():
        assert WorkspaceCapture.objects.all()._erase_generated_payload(identity=c_bound.pk, expired_at=timezone.now()) == 1
    assert author_client.get(f'{url}/{c_bound.pk}/image').status_code == 409
    with pytest.raises(GeneratedDataExpired):
        document_captures.deliver_image(c_bound.pk, **ctx)

    # Cross-user sees 404 (other studio admin still cannot view actor's session)
    other_dev = OrgMembership.objects.filter(org=ctx['studio'].org).exclude(user=ctx['actor']).first().user
    other_dev_client = _client_for(other_dev)
    assert other_dev_client.get(url).status_code in (403, 404)
    # Different session owned by same user gets 404 for another user's session
    other_sess = AssistantSession.objects.create(studio=ctx['studio'], org=ctx['studio'].org, user=member, purpose='workspace')
    assert author_client.get(
        f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{other_sess.pk}/captures"
    ).status_code == 404
    w.delete()


def test_recover_stem_sanitization_exif_rotation_and_revoked_list_isolation(ctx, monkeypatch):
    r1 = Report.objects.create(studio=ctx['studio'], slug='r-one', name='Report One')
    r2 = Report.objects.create(studio=ctx['studio'], slug='r-two', name='Report Two')
    url = f"/s/{ctx['studio'].org.slug}/{ctx['studio'].slug}/api/assistant/sessions/{ctx['session'].pk}/captures"
    client = _client_for(ctx['actor'])

    # 1. Lease recovery on running capture and TTL expiry on accepted capture (immutable CaptureQuerySet)
    c_run, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        raw_payload={
            'report_slug': r1.slug, 'component_id': 'c_run', 'component_title': 'Run',
            'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    c_acc, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        raw_payload={
            'report_slug': r1.slug, 'component_id': 'c_acc', 'component_title': 'Acc',
            'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    now = timezone.now()
    WorkspaceCapture.objects.filter(pk=c_run.pk)._erase_generated_payload  # ensure custom queryset present
    c_run.state = 'running'
    c_run.lease_token = uuid.uuid4()
    c_run.lease_expires_at = now - timedelta(seconds=1)
    c_run.save(update_fields=['state', 'lease_token', 'lease_expires_at'])
    c_acc.accepted_at = now - document_captures.PENDING_TTL - timedelta(seconds=1)
    c_acc.save(update_fields=['accepted_at'])
    assert document_captures.recover() == 2
    c_run.refresh_from_db(); c_acc.refresh_from_db()
    assert c_run.state == 'unconfirmed' and c_run.byte_count > 0
    assert c_acc.state == 'failed' and c_acc.byte_count == 0

    # 2. Stem fallback sanitization for uppercase, dots, reserved names, and >80 chars
    for bad_comp in ('CON', 'Chart.1.Summary', 'Upper_' + ('X' * 110)):
        c_stem, _ = document_captures.admit(
            **ctx,
            operation_uuid=str(uuid.uuid4()),
            origin='live_report',
            raw_payload={
                'report_slug': r1.slug, 'component_id': bad_comp, 'component_title': 'Chart',
                'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
            },
        )
        assert len(c_stem.stem_hint) <= 64
        assert document_captures.run_once() is True
        bindings, _, _ = document_captures.resolve_for_save([c_stem.pk], **ctx)
        assert len(bindings) == 1

    # 3. EXIF-rotated PNG records post-rotation dimensions
    buf = io.BytesIO()
    img = Image.new('RGB', (20, 10), 'navy')
    exif = Image.Exif()
    exif[274] = 6  # Orientation 6: 90 deg CW -> post-rotation size (10, 20)
    img.save(buf, format='PNG', exif=exif.tobytes())
    c_exif, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        raw_payload={
            'report_slug': r1.slug, 'component_id': 'exif_chart', 'component_title': 'EXIF',
            'png_base64': _b64(buf.getvalue()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert document_captures.run_once() is True
    c_exif.refresh_from_db()
    assert c_exif.origin_facts['width'] == 10 and c_exif.origin_facts['height'] == 20

    # 4. NUL bytes in label/component_title, NaN in JSON, and off-report source_url rejected cleanly (409)
    bad_nan = client.post(
        url,
        data='{"operation_uuid":"' + str(uuid.uuid4()) + '","origin":"live_report","payload":{"report_slug":"r-one","component_id":"c1","filters":{"v":NaN},"png_base64":"' + _b64(_png_with_metadata()) + '"}}',
        content_type='application/json',
    )
    assert bad_nan.status_code == 409
    bad_nul = client.post(
        url,
        data=json.dumps({
            'operation_uuid': str(uuid.uuid4()), 'origin': 'live_report', 'label': 'Bad\x00Label',
            'payload': {
                'report_slug': r1.slug, 'component_id': 'c1', 'component_title': 'Title',
                'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert bad_nul.status_code == 409
    bad_url = client.post(
        url,
        data=json.dumps({
            'operation_uuid': str(uuid.uuid4()), 'origin': 'live_report',
            'payload': {
                'report_slug': r1.slug, 'component_id': 'c1', 'component_title': 'Title',
                'source_url': 'https://evil.example/other',
                'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
            },
        }),
        content_type='application/json',
    )
    assert bad_url.status_code == 409

    # 5. Revoking one capture marks only that capture unavailable and list_captures never decrypts payload
    c_r2, _ = document_captures.admit(
        **ctx,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        raw_payload={
            'report_slug': r2.slug, 'component_id': 'r2_c', 'component_title': 'R2',
            'png_base64': _b64(_png_with_metadata()), 'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert document_captures.run_once() is True
    Report.objects.filter(pk=r2.pk).update(present_in_scan=False)

    from apps.core.crypto import EncryptedJSONField
    orig_from_db = EncryptedJSONField.from_db_value
    def guard_payload_decrypt(field, *args):
        assert not (field.model is WorkspaceCapture and field.name == 'payload'), 'list_captures decrypted payload!'
        return orig_from_db(field, *args)
    monkeypatch.setattr(EncryptedJSONField, 'from_db_value', guard_payload_decrypt)

    listed = client.get(url)
    assert listed.status_code == 200
    by_id = {item['id']: item for item in listed.json()['captures']}
    assert by_id[str(c_r2.pk)]['state'] == 'unavailable'
    assert by_id[str(c_r2.pk)]['image_url'] is None
    assert by_id[str(c_exif.pk)]['state'] == 'ready'
    assert client.delete(f'{url}/{c_r2.pk}').status_code == 200
