"""Schema v5 analysis document Git publication, binary PNG transport, activation, and delivery gates."""
from __future__ import annotations

import base64
import copy
import io
import json
import uuid

from PIL import Image
import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.test import Client
from django.utils import timezone

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import (
    authoring_tools as tools,
    disclosure_approval as approval,
    document_captures,
    document_preview,
    native_activation as activation,
    publication_admission as admission,
    publication_flows as combined,
    publication_git,
    publication_operations as flow_worker,
    publisher,
    publisher_process,
    remote_verify_process,
    review_preparation,
    source_review as reviews,
    work,
)
from apps.assistant.document_models import WorkspaceCapture
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    trusted_install,
)
from apps.assistant.tests.test_private_authoring import ctx, make_box  # noqa: F401
from apps.assistant.tests.test_private_work import succeeded_query  # noqa: F401
from apps.assistant.tests.test_publication_git import base as git_trees
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.core import roles
from apps.orgs.models import OrgAssistantConfig
from apps.reports.models import Report, SourceQuarantine
from apps.reports.native_models import NativeReportArtifact

pytestmark = pytest.mark.django_db(transaction=True)


def _png_bytes(color: str = 'navy') -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (16, 12), color).save(buf, format='PNG')
    return buf.getvalue()


def _client_for(user):
    c = Client()
    c.force_login(user)
    c.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    c.defaults['HTTP_X_TRELLUM_CHAT_ACTOR'] = str(user.pk)
    return c


def test_schema5_publication_binary_git_and_admin_only_delivery(
    studio_tree, org_admin, member, grant_studio, assistant_config, fast_renderer, monkeypatch, settings
):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    grant_studio(member, studio_tree, roles.DEVELOPER)
    Report.objects.create(studio=studio_tree, slug='orders', name='Orders')
    studio_tree.default_report_audience = 'studio'
    studio_tree.default_analysis_audience = 'private'
    studio_tree.save(update_fields=['default_report_audience', 'default_analysis_audience'])

    ready_repo(studio_tree)
    # Studio availability exposes can_author_workspace only for Developer/Admin
    dev_avail = _client_for(member).get(f'/s/{studio_tree.org.slug}/{studio_tree.slug}/api/assistant/available?purpose=workspace').json()
    assert dev_avail['can_author_workspace'] is True

    box = make_box(studio_tree, org_admin)
    c = ctx(box)
    cap, _ = document_captures.admit(
        **c,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        stem_hint='orders_chart',
        label='Orders chart',
        raw_payload={
            'report_slug': 'orders',
            'component_id': 'fw_c1',
            'component_title': 'Orders trend',
            'png_base64': base64.b64encode(_png_bytes()).decode('ascii'),
            'filters': {'country': 'US'},
            'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert document_captures.run_once() is True

    slug = 'orders-finding'
    files = [
        {'path': f'reports/{slug}/report.yaml', 'content': f'kind: analysis\nslug: {slug}\nname: Orders Finding\nauthor: Analytics\n'},
        {'path': f'reports/{slug}/content.md', 'content': '## Finding\n\nOrders trend.\n\n![Orders trend](evidence/orders_chart.png)\n'},
    ]
    saved = json.loads(tools.execute(box, 'create_private_source', {'files': files, 'capture_ids': [str(cap.pk)]}))
    assert document_preview.run_once() is True

    repo = ready_repo(
        studio=studio_tree,
        repo_url='https://github.com/owner/repository.git',
        branch='main',
        auth_method='https_token',
        token='synthetic-token',
    )
    root, reports_tree = git_trees()
    proof = copy.deepcopy(PROOF)
    proof.update(root_tree=root['sha'], reports_tree=reports_tree['sha'], path=f'reports/{slug}')
    monkeypatch.setattr(remote_verify_process, 'run', lambda value, **kw: {'state': 'success', 'proof': copy.deepcopy(proof)})

    # Verify publication_git additions handles binary PNG + JSON sidecar
    cap.refresh_from_db()
    add_files = [
        *files,
        {'path': f'reports/{slug}/evidence/orders_chart.png', 'content_base64': cap.payload['png_b64']},
        {'path': f'reports/{slug}/evidence/orders_chart.json', 'content': cap.payload['sidecar_json']},
    ]
    git_additions = publication_git.additions(add_files, slug)
    assert [entry['path'] for entry in git_additions] == sorted([f['path'] for f in add_files])

    # Run review preparation + check schema=5 manifest + capture evidence
    w = work.WorkRevision.objects.get(pk=saved['revision_id']).work
    rev = work.WorkRevision.objects.get(pk=saved['revision_id'])
    prep_op_id = str(uuid.uuid4())
    prep = review_preparation.admit(w, rev, audience={'audience': 'private', 'grants': []}, identity=prep_op_id, **c)
    assert document_preview.run_once() is True
    assert review_preparation.process_next() is True
    prep.refresh_from_db()
    assert prep.state == 'done' and prep.review_id

    review_row = prep.review
    summary = reviews.read_review(review_row, **c)
    snap = summary['snapshot']
    assert snap['schema'] == 5
    assert snap['content_kind'] == 'analysis'
    assert len(snap['evidence_captures']) == 1
    assert any(item.get('binary') is True and item['path'].endswith('evidence/orders_chart.png') for item in snap['manifest'])

    # Disclosure approval + combined publication flow + activation
    client = _client_for(org_admin)
    base_api = f'/s/{studio_tree.org.slug}/{studio_tree.slug}/api/assistant/sessions/{box.session.pk}'
    pub_meta = client.get(f'{base_api}/publication-access').json()
    assert pub_meta['default_audience'] == 'studio'
    assert pub_meta['default_analysis_audience'] == 'private'

    disc_resp = client.get(f'{base_api}/reviews/{review_row.pk}/disclosure')
    assert disc_resp.status_code == 200, disc_resp.content
    disc = disc_resp.json()
    assert disc['dispatch_available'] is True
    assert disc['content_kind'] == 'analysis'
    assert len(disc['evidence_captures']) == 1

    calls = []
    def transport(value, *, alive):
        assert alive() and not connection.in_atomic_block
        calls.append(copy.deepcopy(value))
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {
                'repository_node': 'R_12', 'repository_number': 12, 'ref_node': 'REF_12_main',
                'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports_tree,
            }}
        add_paths = [a['path'] for a in value['request']['additions']]
        assert f'reports/{slug}/evidence/orders_chart.png' in add_paths
        assert f'reports/{slug}/evidence/orders_chart.json' in add_paths
        return successful(value['request'])
    monkeypatch.setattr(publisher_process, 'run', transport)

    pub_resp = client.post(
        f'{base_api}/reviews/{review_row.pk}/publish-report',
        {
            'operation_id': str(uuid.uuid4()),
            'approval_token': disc['approval_token'],
            'policy': disc['policy'],
            'acknowledged': True,
        },
        content_type='application/json',
    )
    assert pub_resp.status_code == 202, pub_resp.content
    result = pub_resp.json()
    assert result['state'] == 'queued'
    assert flow_worker.process_next() is True
    activation.process_next()
    live = client.get(result['status_url']).json()
    assert live['state'] == 'succeeded' and live['live'] is True and live['repository_saved'] is True

    report = Report.objects.get(studio=studio_tree, slug=slug)
    assert report.kind == Report.KIND_ANALYSIS
    assert report.audience == Report.AUDIENCE_PRIVATE
    assert NativeReportArtifact.objects.filter(report=report).exists()
    assert SourceQuarantine.objects.filter(studio_identity=studio_tree.pk, slug=slug).exists()

    # Delivery host: Admin sees Access link; Developer does not; Regenerate controls absent even if expired
    admin_page = _client_for(org_admin).get(f'/s/{studio_tree.org.slug}/{studio_tree.slug}/r/{slug}/')
    assert admin_page.status_code == 200
    admin_html = admin_page.content.decode('utf-8')
    assert f'/s/{studio_tree.org.slug}/{studio_tree.slug}/r/{slug}/access' in admin_html
    assert 'data-native-regeneration' not in admin_html

    dev_page = _client_for(member).get(f'/s/{studio_tree.org.slug}/{studio_tree.slug}/r/{slug}/')
    assert dev_page.status_code == 200
    assert f'/s/{studio_tree.org.slug}/{studio_tree.slug}/r/{slug}/access' not in dev_page.content.decode('utf-8')

    Report.objects.filter(pk=report.pk).update(data_expired_at=timezone.now())
    expired_html = _client_for(org_admin).get(f'/s/{studio_tree.org.slug}/{studio_tree.slug}/r/{slug}/').content.decode('utf-8')
    assert 'This analysis preview expired' in expired_html
    assert 'data-native-regeneration' not in expired_html


def test_review_marks_stale_if_bound_capture_expires(
    studio_tree, org_admin, assistant_config, fast_renderer, monkeypatch, settings
):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    Report.objects.create(studio=studio_tree, slug='orders', name='Orders')
    ready_repo(
        studio=studio_tree, repo_url='https://github.com/owner/repository.git', branch='main', auth_method='none'
    )
    box = make_box(studio_tree, org_admin)
    c = ctx(box)
    cap, _ = document_captures.admit(
        **c,
        operation_uuid=str(uuid.uuid4()),
        origin='live_report',
        stem_hint='orders_chart',
        label='Orders chart',
        raw_payload={
            'report_slug': 'orders', 'component_id': 'c1', 'component_title': 'Orders',
            'png_base64': base64.b64encode(_png_bytes()).decode('ascii'),
            'filters': {}, 'captured_at': '2026-10-07T10:00:00Z',
        },
    )
    assert document_captures.run_once() is True
    files = [
        {'path': 'reports/stale-doc/report.yaml', 'content': 'kind: analysis\nslug: stale-doc\nname: Stale Doc\n'},
        {'path': 'reports/stale-doc/content.md', 'content': '![Orders](evidence/orders_chart.png)\n'},
    ]
    saved = json.loads(tools.execute(box, 'create_private_source', {'files': files, 'capture_ids': [str(cap.pk)]}))
    assert document_preview.run_once() is True
    root, reports_tree = git_trees()
    proof = copy.deepcopy(PROOF)
    proof.update(root_tree=root['sha'], reports_tree=reports_tree['sha'], path='reports/stale-doc')
    monkeypatch.setattr(remote_verify_process, 'run', lambda value, **kw: {'state': 'success', 'proof': copy.deepcopy(proof)})
    w = work.WorkRevision.objects.get(pk=saved['revision_id']).work
    rev = work.WorkRevision.objects.get(pk=saved['revision_id'])
    prep = review_preparation.admit(w, rev, audience={'audience': 'private', 'grants': []}, identity=str(uuid.uuid4()), **c)
    assert document_preview.run_once() is True
    assert review_preparation.process_next() is True
    prep.refresh_from_db()
    assert reviews.read_review(prep.review, **c)['status'] == 'unverified'
    with transaction.atomic():
        assert WorkspaceCapture.objects.all()._erase_generated_payload(identity=cap.pk, expired_at=timezone.now()) == 1
    res = reviews.read_review(prep.review, **c)
    assert res['status'] == 'stale'
    assert 'capture_evidence_unavailable' in res['reasons']
