"""Analysis document authoring tools, isolated preview lifecycle, CSP, and SQL bounds."""
from __future__ import annotations

import base64
import io
import json
import uuid

from PIL import Image
import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.assistant import authoring_tools as tools, document_captures, document_preview, private_preview, work
from apps.assistant.document_models import DocumentPreviewPreparation, PreparedDocumentPreview
from apps.assistant.models import AssistantSession
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    synthetic_candidate,
    trusted_install,
)
from apps.assistant.tests.test_private_authoring import ctx, make_box  # noqa: F401
from apps.assistant.tests.test_private_work import succeeded_query  # noqa: F401
from apps.assistant.tests.test_source_access import ready_source_context as source_context  # noqa: F401
from apps.core import roles
from apps.orgs.models import OrgAssistantConfig
from apps.reports.models import Report

pytestmark = pytest.mark.django_db(transaction=True)


def _png_b64(color: str = 'navy') -> str:
    buf = io.BytesIO()
    Image.new('RGB', (16, 12), color).save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('ascii')


def _client_for(user):
    c = Client()
    c.force_login(user)
    c.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    c.defaults['HTTP_X_TRELLUM_CHAT_ACTOR'] = str(user.pk)
    return c


def _ready_capture(context, *, report_slug: str = 'sales', component_id: str = 'fw_c1', label: str = 'Sales Chart'):
    row, _ = document_captures.admit(
        **context,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        stem_hint='sales_chart',
        label=label,
        raw_payload={
            'report_slug': report_slug,
            'component_id': component_id,
            'component_title': label,
            'png_base64': _png_b64(),
            'filters': {'country': 'NL'},
            'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert document_captures.run_once() is True
    row.refresh_from_db()
    return row


@pytest.fixture
def auth_box(studio_tree, org_admin, assistant_config):
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    Report.objects.create(studio=studio_tree, slug='sales', name='Sales Overview')
    return make_box(studio_tree, org_admin)


def test_tools_create_inherit_preview_keep_and_csp(auth_box, fast_renderer):
    context = ctx(auth_box)
    cap = _ready_capture(context)

    listed = json.loads(tools.execute(auth_box, 'list_workspace_captures', {}))
    assert len(listed['captures']) == 1 and listed['captures'][0]['id'] == str(cap.pk)

    article_files = [
        {'path': 'reports/q3-story/report.yaml', 'content': 'kind: analysis\nslug: q3-story\nname: Q3 Story\nauthor: Analytics\n'},
        {'path': 'reports/q3-story/content.md', 'content': '## Finding\n\nSales grew.\n\n![Sales chart](evidence/sales_chart.png)\n'},
    ]
    created = json.loads(tools.execute(auth_box, 'create_private_source', {'files': article_files, 'capture_ids': [str(cap.pk)]}))
    assert created['source_kind'] == 'analysis_document'
    assert created['preview_preparation']['id']

    # Run isolated document preview worker via fast_renderer
    assert document_preview.run_once() is True
    prep_id = created['preview_preparation']['id']
    delivered = document_preview.deliver(prep_id, **context)
    assert delivered['title'] == 'Q3 Story'
    assert delivered['document_format'] == 'article'
    assert 'img-src data:' in delivered['html']
    assert 'data:image/png;base64,' in delivered['html']
    assert 'Sales Overview' in delivered['html']

    # Contrast: standard Private Report native preview keeps img-src 'none'
    _, _, candidate = synthetic_candidate(context)
    rep_job = private_preview.admit(candidate, idempotency_key='rep-csp', **context)
    assert private_preview.run_once() is True
    rep_delivered = private_preview.deliver(rep_job.pk, **context)
    assert 'img-src &#x27;none&#x27;' in rep_delivered['html']

    # Keep pins exact prepared document preview; editing creates v2 and keeps v1 pinned
    kept = document_preview.keep(prep_id, **context)
    assert kept['kept_document_preview'] == delivered['id']
    auth_box.call_identity = uuid.uuid4().hex
    edited_files = [
        {'path': 'reports/q3-story/report.yaml', 'content': 'kind: analysis\nslug: q3-story\nname: Q3 Story Updated\nauthor: Analytics\n'},
        {'path': 'reports/q3-story/content.md', 'content': '## Updated\n\nRevised note.\n\n![Sales chart](evidence/sales_chart.png)\n'},
    ]
    # Omitting capture_ids inherits from parent revision
    edited = json.loads(tools.execute(auth_box, 'append_private_source', {
        'work_id': created['work_id'],
        'expected_revision': created['revision_id'],
        'files': edited_files,
    }))
    assert document_preview.run_once() is True
    edited_prep_id = edited['preview_preparation']['id']
    assert edited_prep_id != prep_id

    page = list(private_preview.overview(**context).object_list)
    doc_row = next(r for r in page if str(r['id']) == created['work_id'])
    assert doc_row['output_kind'] == 'analysis_document'
    assert str(doc_row['kept_document_preview_id']) == delivered['id']
    assert str(doc_row['kept_preparation']) == prep_id
    assert str(doc_row['preparation']) == edited_prep_id

    # HTTP endpoints for document preview preparation & cancel
    client = _client_for(auth_box.actor)
    base = f"/s/{context['studio'].org.slug}/{context['studio'].slug}/api/assistant/sessions/{context['session'].pk}"
    status_resp = client.get(f"{base}/document-preparations/{edited_prep_id}")
    assert status_resp.status_code == 200 and status_resp.json()['content_url']
    content_resp = client.get(status_resp.json()['content_url'])
    assert content_resp.status_code == 200 and content_resp.json()['title'] == 'Q3 Story Updated'

    cancel_prep = document_preview.admit(created['work_id'], edited['revision_id'], idempotency_key='to-cancel', **context)
    assert cancel_prep.state == 'accepted'
    assert document_preview.admit(created['work_id'], edited['revision_id'], idempotency_key='to-cancel', **context).pk == cancel_prep.pk
    assert document_preview.cancel(cancel_prep.pk, **context)['state'] == 'cancelled'


def test_presentation_document_preview_and_flat_overview_queries(auth_box, fast_renderer):
    context = ctx(auth_box)
    cap = _ready_capture(context)
    pres_files = [
        {'path': 'reports/board-deck/report.yaml', 'content': 'kind: analysis\nformat: presentation\nslug: board-deck\nname: Board Deck\n'},
        {'path': 'reports/board-deck/slides.yaml', 'content': (
            'version: 1\nslides:\n'
            '  - id: s1\n    layout: title\n    title: Board Deck\n    text: Intro\n'
            '  - id: s2\n    layout: image-text\n    title: Sales\n    text: Growth chart.\n'
            '    image: evidence/sales_chart.png\n    alt: Sales chart\n'
        )},
    ]
    created = json.loads(tools.execute(auth_box, 'create_private_source', {'files': pres_files, 'capture_ids': [str(cap.pk)]}))
    assert document_preview.run_once() is True
    delivered = document_preview.deliver(created['preview_preparation']['id'], **context)
    assert delivered['document_format'] == 'presentation'
    assert 'fw-presentation-toc' in delivered['html'] and 'fw-slide' in delivered['html']

    with CaptureQueriesContext(connection) as qctx:
        rows = list(private_preview.overview(**context).object_list)
    assert len(rows) == 1 and rows[0]['document_format'] == 'presentation'
    assert len(qctx) <= 15


def test_append_with_empty_capture_ids_clears_inheritance_and_blocks_referenced_image(auth_box, fast_renderer):
    context = ctx(auth_box)
    cap = _ready_capture(context)
    files = [
        {'path': 'reports/clear-caps/report.yaml', 'content': 'kind: analysis\nslug: clear-caps\nname: Clear\n'},
        {'path': 'reports/clear-caps/content.md', 'content': '![C](evidence/sales_chart.png)\n'},
    ]
    created = json.loads(tools.execute(auth_box, 'create_private_source', {'files': files, 'capture_ids': [str(cap.pk)]}))
    assert document_preview.run_once() is True
    auth_box.call_identity = uuid.uuid4().hex
    res = tools.execute(auth_box, 'append_private_source', {
        'work_id': created['work_id'],
        'expected_revision': created['revision_id'],
        'files': files,
        'capture_ids': [],
    })
    assert res.startswith('Error: Referenced evidence capture')


@pytest.mark.heavy
def test_real_bwrap_sandbox_renders_analysis_document(auth_box, trusted_install):
    context = ctx(auth_box)
    cap = _ready_capture(context)
    files = [
        {'path': 'reports/bwrap-doc/report.yaml', 'content': 'kind: analysis\nslug: bwrap-doc\nname: Bwrap Doc\n'},
        {'path': 'reports/bwrap-doc/content.md', 'content': '## Real Sandbox\n\n![Sales](evidence/sales_chart.png)\n'},
    ]
    created = json.loads(tools.execute(auth_box, 'create_private_source', {'files': files, 'capture_ids': [str(cap.pk)]}))
    assert document_preview.run_once() is True
    job = DocumentPreviewPreparation.objects.get(pk=created['preview_preparation']['id'])
    assert job.state == 'ready', job.message
    delivered = document_preview.deliver(job.pk, **context)
    assert 'Real Sandbox' in delivered['html'] and 'img-src data:' in delivered['html']
    assert PreparedDocumentPreview.objects.filter(preparation=job).exists()


def test_expired_query_pin_in_authoring_context_does_not_block_analysis_document(
    source_context, assistant_config, fast_renderer
):
    from apps.assistant.tests.test_private_work import expire_query_result, succeeded_query
    studio, actor, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    Report.objects.create(studio=studio, slug='sales', name='Sales Overview')
    box = make_box(studio, actor, session=session)
    context = ctx(box)
    q = succeeded_query(context, grant)
    _, _ = work.create_work(
        files=[{'path': 'analysis.py', 'content': 'print(1)\n'}],
        source_query_ids=[q.pk],
        **context,
    )
    from apps.assistant import authoring_access as access
    access.remember(box, [{'id': str(q.pk), 'policy': q.policy_fingerprint}])
    expire_query_result(q)

    cap = _ready_capture(context)
    files = [
        {'path': 'reports/after-expiry/report.yaml', 'content': 'kind: analysis\nslug: after-expiry\nname: After Expiry\n'},
        {'path': 'reports/after-expiry/content.md', 'content': '![Sales](evidence/sales_chart.png)\n'},
    ]
    created = json.loads(tools.execute(box, 'create_private_source', {'files': files, 'capture_ids': [str(cap.pk)]}))
    assert created['source_kind'] == 'analysis_document'
    assert document_preview.run_once() is True
