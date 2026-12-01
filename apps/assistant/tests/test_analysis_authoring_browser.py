"""Chromium E2E journey for Analysis authoring, evidence upload, preview, and publication."""
from __future__ import annotations

import base64
import copy
import io
import json
import os
from pathlib import Path
import re
import uuid

from PIL import Image
import pytest
from django.db import connection
from playwright.sync_api import expect, sync_playwright

from apps.assistant import (
    authoring_tools as tools,
    document_captures,
    document_preview,
    native_activation as activation,
    publication_operations as flow_worker,
    publisher_process,
    remote_verify_process,
    review_preparation,
    turns,
)
from apps.assistant.tests.private_preview_fixtures import (  # noqa: F401
    fast_renderer,
    installed_package,
    trusted_install,
)
from apps.assistant.tests.test_private_authoring import make_box  # noqa: F401
from apps.assistant.tests.test_publication_git import base as git_trees
from apps.assistant.tests.test_publisher import successful
from apps.assistant.tests.test_remote_verification import PROOF
from apps.assistant.tests.test_workspace_browser import ensure_work_overview
from apps.orgs.models import OrgAssistantConfig
from apps.reports.models import Report
from apps.studios.models import StudioRepo

SCRATCH_ARTIFACTS = Path(
    os.environ.get(
        'TRELLUM_UI_ARTIFACTS',
        '/home/haarbal/.t3/userdata/providers/antigravity/'
        'ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/'
        'antigravity-acp/brain/7b0e69f6-2c7a-446c-b5e8-16f89a433e40/scratch',
    )
)


def _png_bytes(color: str = 'navy') -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (64, 40), color).save(buf, format='PNG')
    return buf.getvalue()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('phone', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_analysis_authoring_upload_preview_and_publish_journey(
    live_server,
    studio_tree,
    org_admin,
    viewer,
    login,
    assistant_config,
    fast_renderer,
    monkeypatch,
    settings,
    tmp_path,
    phone,
):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    studio_tree.default_report_audience = 'studio'
    studio_tree.default_analysis_audience = 'private'
    studio_tree.save(update_fields=['default_report_audience', 'default_analysis_audience'])
    Report.objects.create(studio=studio_tree, slug='revenue', name='Revenue Summary')
    from apps.core.demo_chat.data import context as demo_context
    from trellum.preview import export_preview, render_preview

    studio_tree.ensure_dirs()
    rev_out = studio_tree.output_dir / 'revenue'
    rev_out.mkdir(parents=True, exist_ok=True)
    (rev_out / 'index.html').write_text(
        render_preview(export_preview(demo_context('Revenue Summary'))),
        encoding='utf-8',
    )
    StudioRepo.objects.create(
        studio=studio_tree,
        repo_url='https://github.com/owner/repository.git',
        branch='main',
        auth_method='https_token',
        token='synthetic-token',
    )

    slug = 'q3-revenue-story'
    root, reports_tree = git_trees()
    proof = copy.deepcopy(PROOF)
    proof.update(root_tree=root['sha'], reports_tree=reports_tree['sha'], path=f'reports/{slug}')
    monkeypatch.setattr(remote_verify_process, 'run', lambda value, **kw: {'state': 'success', 'proof': copy.deepcopy(proof)})

    def transport(value, *, alive):
        assert alive() and not connection.in_atomic_block
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {
                'repository_node': 'R_12', 'repository_number': 12, 'ref_node': 'REF_12_main',
                'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports_tree,
            }}
        return successful(value['request'])

    monkeypatch.setattr(publisher_process, 'run', transport)

    capture_path = tmp_path / 'revenue.trellum-capture.json'
    capture_path.write_text(
        json.dumps({
            'format': 'trellum-analysis-capture',
            'version': 1,
            'image': {'mime_type': 'image/png', 'data_base64': base64.b64encode(_png_bytes()).decode('ascii')},
            'source': {
                'report_slug': 'revenue',
                'report_name': 'Revenue Summary',
                'url': None,
                'component_id': 'fw_c1',
                'component_title': 'Monthly Revenue',
                'captured_at': '2026-10-07T10:00:00Z',
                'source_built_at': None,
                'filters': {'region': 'EMEA'},
            },
        }),
        encoding='utf-8',
    )

    base = f'{live_server.url}/s/{studio_tree.org.slug}/{studio_tree.slug}'
    SCRATCH_ARTIFACTS.mkdir(parents=True, exist_ok=True)
    size = 'mobile' if phone else 'desktop'
    viewport = {'width': 390, 'height': 844} if phone else {'width': 1440, 'height': 900}

    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # Viewer must not see Create analysis CTA or can_author_workspace
        viewer_client = login(viewer)
        assert viewer_client.get(
            f'/s/{studio_tree.org.slug}/{studio_tree.slug}/api/assistant/available?purpose=workspace'
        ).json()['can_author_workspace'] is False
        vctx = browser.new_context(viewport=viewport)
        vctx.add_cookies([{'name': k, 'value': c.value, 'url': live_server.url} for k, c in viewer_client.cookies.items()])
        vpage = vctx.new_page()
        vpage.goto(base + '/analyses')
        expect(vpage.locator('#createAnalysisBtn')).to_have_count(0)
        vctx.close()

        # Admin / Developer full flow
        admin_client = login(org_admin)
        context = browser.new_context(viewport=viewport)
        context.add_cookies([{'name': k, 'value': c.value, 'url': live_server.url} for k, c in admin_client.cookies.items()])
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))

        dark_js = (
            "document.documentElement.dataset.theme = 'dark'; "
            "document.querySelectorAll('.tl-console-shell').forEach("
            "el => el.setAttribute('data-console-theme', 'dark'));"
        )
        page.goto(base + '/')
        expect(page.locator('.tl-console-nav' if size == 'desktop' else '.tl-console-header')).to_be_visible()
        page.evaluate(dark_js)
        portal_layout = page.evaluate("""() => {
            const nav = document.querySelector('.tl-console-nav');
            return {
                clientWidth: document.documentElement.clientWidth,
                navWidth: nav ? nav.getBoundingClientRect().width : 0,
            };
        }""")

        page.goto(base + '/analyses')
        create_btn = page.locator('#createAnalysisBtn')
        expect(create_btn).to_be_visible()
        page.evaluate(dark_js)
        btn_metrics = page.evaluate("""() => {
            const btn = document.getElementById('createAnalysisBtn');
            const toggle = document.querySelector('.summary-right .view-toggle');
            const cs = getComputedStyle(btn);
            return {
                color: cs.color,
                height: btn.getBoundingClientRect().height,
                toggleHeight: toggle ? toggle.getBoundingClientRect().height : null,
            };
        }""")
        assert btn_metrics['color'] == 'rgb(255, 255, 255)', btn_metrics
        if size == 'desktop':
            assert abs(btn_metrics['height'] - 28.0) <= 1.0, btn_metrics
            if btn_metrics['toggleHeight'] is not None:
                assert abs(btn_metrics['height'] - btn_metrics['toggleHeight']) <= 1.0, btn_metrics
        else:
            assert abs(btn_metrics['height'] - 44.0) <= 1.0, btn_metrics
        page.screenshot(path=str(SCRATCH_ARTIFACTS / f'analysis-{size}-analyses.png'))

        create_btn.click()
        page.wait_for_url('**/chat?intent=analysis')
        expect(page.locator('#assistantInput')).to_have_attribute('placeholder', 'Describe the finding or analysis you want to build…')
        expect(page.locator('#assistantAttachEvidence')).to_be_visible()
        page.evaluate(dark_js)
        chat_layout = page.evaluate("""() => {
            const nav = document.querySelector('.tl-console-nav');
            const addBtn = document.getElementById('assistantAddContext');
            const evBtn = document.getElementById('assistantAttachEvidence');
            const ar = addBtn.getBoundingClientRect();
            const er = evBtn.getBoundingClientRect();
            const noOverlap = er.right <= ar.left || er.left >= ar.right || er.bottom <= ar.top || er.top >= ar.bottom;
            return {
                clientWidth: document.documentElement.clientWidth,
                navWidth: nav ? nav.getBoundingClientRect().width : 0,
                addHeight: ar.height,
                evHeight: er.height,
                noOverlap,
            };
        }""")
        assert chat_layout['clientWidth'] == portal_layout['clientWidth'], (chat_layout, portal_layout)
        if size == 'desktop':
            assert abs(chat_layout['navWidth'] - portal_layout['navWidth']) <= 1.0, (chat_layout, portal_layout)
        assert abs(chat_layout['evHeight'] - chat_layout['addHeight']) <= 1.5, chat_layout
        assert chat_layout['noOverlap'] is True, chat_layout
        page.screenshot(path=str(SCRATCH_ARTIFACTS / f'analysis-{size}-composer.png'))

        # Upload .trellum-capture.json -> polls to ready chip
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/captures')):
            page.locator('#assistantCaptureFile').set_input_files(str(capture_path))
        assert document_captures.run_once() is True
        chip = page.locator('#assistantCaptureChips .assistant-capture-chip')
        expect(chip).to_have_attribute('data-capture-state', 'ready', timeout=15000)
        expect(chip).to_contain_text('Imported · user supplied')
        expect(chip.locator('img')).to_have_attribute(
            'src',
            re.compile(rf'^/s/{studio_tree.org.slug}/{studio_tree.slug}/api/assistant/sessions/\d+/captures/.+/image$'),
        )
        expect(chip.locator('img')).to_be_visible()
        expect(chip.locator('img')).to_have_js_property('complete', True, timeout=15000)
        assert chip.locator('img').evaluate('img => img.naturalWidth > 0')

        # Author saves analysis_document referencing uploaded capture
        sid = int(page.evaluate('new URL(location.href).searchParams.get("conversation")'))
        from apps.assistant.document_models import WorkspaceCapture
        from apps.assistant.models import AssistantSession
        session = AssistantSession.objects.get(pk=sid)
        cap_id = chip.get_attribute('data-capture-id')
        stem = WorkspaceCapture.objects.get(pk=cap_id).stem_hint
        box = make_box(studio_tree, org_admin, session=session)
        saved = json.loads(tools.execute(box, 'create_private_source', {
            'files': [
                {'path': f'reports/{slug}/report.yaml', 'content': f'kind: analysis\nslug: {slug}\nname: Q3 Revenue Story\nauthor: Analytics\n'},
                {'path': f'reports/{slug}/content.md', 'content': f'## Overview\n\nEMEA drove growth.\n\n![Monthly Revenue](evidence/{stem}.png)\n'},
            ],
            'capture_ids': [cap_id],
        }))
        turns.release(session)
        assert document_preview.run_once() is True

        # Reload workspace so sidebar & capture binding reflect saved draft, then open draft preview
        page.reload()
        expect(page.locator('#assistantCaptureChips .assistant-capture-chip-x')).to_be_disabled()
        ensure_work_overview(page)
        work_btn = page.locator(f'#privateWorkList li[data-work="{saved["work_id"]}"] button.assistant-work-open')
        expect(work_btn).to_be_visible()
        work_btn.click()

        frame_loc = page.locator('#privateReportFrame iframe')
        expect(frame_loc).to_be_visible(timeout=15000)
        frame = frame_loc.content_frame
        expect(frame.locator('img')).to_be_visible(timeout=15000)
        expect(frame.locator('img')).to_have_js_property('complete', True, timeout=15000)
        assert frame.locator('img').evaluate('img => img.naturalWidth > 0')
        expect(page.locator('#privateReportKeep')).to_be_enabled()
        page.locator('#privateReportKeep').click()
        expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(SCRATCH_ARTIFACTS / f'analysis-{size}-workspace.png'), animations='disabled')

        # Select an analysis section heading via Select + Queue + Use in chat (staged without auto-sending)
        expect(page.locator('#privateReportSelect')).to_be_enabled(timeout=10000)
        page.locator('#privateReportSelect').click()
        expect(page.locator('#privateReportSelect')).to_have_attribute('aria-pressed', 'true')
        heading = frame.locator('h2', has_text='Overview').first
        expect(heading).to_be_visible(timeout=10000)
        heading.click()
        expect(frame.locator('#fwrvPop')).to_be_visible(timeout=10000)
        frame.locator('#fwrvPopText').fill('Tighten EMEA growth takeaway')
        frame.locator('#fwrvPopQueue').click()
        expect(page.locator('#privateQueueCount')).to_have_text('1', timeout=10000)
        page.locator('#privateReportQueue').click()
        expect(page.locator('#privateQueueUse')).to_be_visible(timeout=10000)
        page.locator('#privateQueueUse').click()
        expect(page.locator('#assistantInput')).to_be_visible(timeout=10000)
        assert 'Tighten EMEA growth takeaway' in page.locator('#assistantInput').input_value()
        page.locator('#assistantInput').fill('')
        page.locator('#privateOverlayClose').click()

        # Open Publish analysis compact drawer
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')):
            page.locator('#publicationReviewOpen').click()
        expect(page.locator('#compactHeading')).to_have_text('Publish analysis')
        assert document_preview.run_once() is True
        assert review_preparation.process_next() is True
        expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.', timeout=15000)
        expect(page.locator('#compactAccessSummary')).to_have_text('Restricted')
        ev_box = page.locator('#compactEvidence')
        expect(ev_box).to_be_visible()
        ev_text = ev_box.inner_text()
        assert '[object Object]' not in ev_text
        assert 'Imported · user supplied' in ev_text
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(SCRATCH_ARTIFACTS / f'analysis-{size}-publish.png'), animations='disabled')

        # Approve and publish
        page.locator('#compactApproval').check()
        page.locator('#compactPublish').click()
        expect(page.locator('#compactStatus')).to_contain_text('Waiting to publish', timeout=15000)
        assert flow_worker.process_next() is True
        activation.process_next()
        expect(page.locator('#compactStatus')).to_have_text('Analysis published', timeout=15000)
        expect(page.locator('#compactOpen')).to_have_text('Open analysis')
        page.locator('#compactOpen').click()

        # Verify published frozen analysis page
        page.wait_for_url(f'**/r/{slug}/')
        expect(page.locator('a', has_text='Access')).to_be_visible()
        expect(page.locator('[data-native-regeneration]')).to_have_count(0)
        pub_frame = page.locator('[data-native-frame] iframe').content_frame
        expect(pub_frame.locator('img')).to_be_visible(timeout=15000)
        expect(pub_frame.locator('img')).to_have_js_property('complete', True, timeout=15000)
        assert pub_frame.locator('img').evaluate('img => img.naturalWidth > 0')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(SCRATCH_ARTIFACTS / f'analysis-{size}-published.png'), animations='disabled')

        # Check Studio Analyses directory list & card footer copy
        page.goto(base + '/analyses')
        expect(page.locator('.list-status[title="Frozen analysis version"]')).to_be_visible(timeout=15000)
        page.get_by_role('button', name='Card view').click()
        expect(page.locator('.card-footer', has_text='Frozen analysis version')).to_be_visible(timeout=15000)

        # Verify fallback chart-picker Capture for analysis, context note, and Add to chat / Add & open chat
        page.goto(base + '/r/revenue/?display=console')
        expect(page.locator('#fwOptionsDropdown [data-item-id="capture-analysis"]')).to_be_attached(timeout=10000)
        scroll_before = page.evaluate('window.scrollY')
        if size == 'desktop':
            def open_capture_via_options():
                opts_btn = page.locator('#fwOptionsBtn')
                expect(opts_btn).to_be_visible(timeout=10000)
                opts_btn.click()
                page.wait_for_function(
                    "() => { const d = document.getElementById('fwOptionsDropdown'); "
                    "return d && d.classList.contains('open') "
                    "&& getComputedStyle(d).transform === 'matrix(1, 0, 0, 1, 0, 0)'; }"
                )
                cap_item = page.locator('#fwOptionsDropdown [data-item-id="capture-analysis"]')
                expect(cap_item).to_be_visible(timeout=5000)
                cap_item.click()

            open_capture_via_options()
        else:
            mob_opts = page.locator('.rmw-mobile-options')
            expect(mob_opts).to_be_visible(timeout=10000)
            mob_opts.select_option('capture-analysis')
        pick_target = page.locator('.rmw-pick-target').first
        expect(pick_target).to_be_visible(timeout=10000)
        expect(page.locator('.rmw-pick-cancel')).to_be_focused()
        assert page.evaluate('window.scrollY') == scroll_before
        if size == 'desktop':
            # Re-selecting Capture for analysis while already picking keeps picker active;
            # pressing Escape cancels cleanly and restores focus without scrolling.
            open_capture_via_options()
            expect(page.locator('.rmw-pick-bar')).to_be_visible()
            expect(page.locator('.rmw-pick-target')).to_have_count(1)
            page.keyboard.press('Escape')
            expect(page.locator('.rmw-pick-bar')).to_have_count(0)
            expect(page.locator('.rmw-pick-target')).to_have_count(0)
            assert page.evaluate('window.scrollY') == scroll_before
            open_capture_via_options()
            expect(page.locator('.rmw-pick-target').first).to_be_visible(timeout=10000)
        pick_target.click()
        cap_dialog = page.locator('dialog.rmw-cap-dialog')
        expect(cap_dialog).to_be_visible(timeout=10000)
        expect(page.locator('#rmwCapDest optgroup')).to_be_attached(timeout=10000)
        expect(page.locator(f'#rmwCapDest option[value="{sid}"]')).to_be_attached(timeout=10000)
        expect(page.locator(f'#rmwCapDest option[value="{sid}"]')).to_contain_text(f'Untitled analysis chat #{sid}')
        expect(page.locator('#rmwCapHint')).to_contain_text('Creates a new private chat in AI workspace')
        expect(page.locator('#rmwCapNote')).to_be_visible()
        expect(page.locator('#rmwCapAdd')).to_be_visible()
        expect(page.locator('#rmwCapSend')).to_be_visible()
        page.locator('#rmwCapDest').select_option(str(sid))
        expect(page.locator('#rmwCapHint')).to_contain_text(f'Untitled analysis chat #{sid}')
        page.locator('#rmwCapNote').fill('Highlight the September revenue peak')
        page.screenshot(path=str(SCRATCH_ARTIFACTS / f'analysis-{size}-capture-modal.png'))

        session.refresh_from_db()
        transcript_before = len(session.transcript)
        page.locator('#rmwCapAdd').click()
        expect(cap_dialog).to_be_hidden(timeout=10000)
        toast = page.locator('.rmw-cap-toast')
        expect(toast).to_be_visible(timeout=10000)
        expect(toast).to_contain_text(f'added to "Untitled analysis chat #{sid}"')
        expect(toast.locator('.rmw-cap-toast-btn')).to_have_text('Capture another')
        expect(toast.locator('.rmw-cap-toast-link')).to_have_text('Open chat')
        assert '/r/revenue/' in page.url
        assert document_captures.run_once() is True
        from apps.assistant.document_models import WorkspaceCapture
        caps = list(WorkspaceCapture.objects.filter(session_id=sid, state='ready').order_by('created_at', 'pk'))
        assert len(caps) == 2 and caps[-1].origin_facts.get('note') == 'Highlight the September revenue peak'

        toast.locator('.rmw-cap-toast-btn').click()
        pick_again = page.locator('.rmw-pick-target').first
        expect(pick_again).to_be_visible(timeout=10000)
        expect(page.locator('.rmw-pick-cancel')).to_be_focused()
        assert page.evaluate('window.scrollY') == scroll_before
        pick_again.click()
        expect(cap_dialog).to_be_visible(timeout=10000)
        expect(page.locator('#rmwCapDest')).to_have_value(str(sid))
        expect(page.locator(f'#rmwCapDest option[value="{sid}"]')).to_contain_text('(last used)')
        page.locator('#rmwCapNote').fill('Compare regional trend')
        page.locator('#rmwCapSend').click()
        page.wait_for_url(lambda u: f'conversation={sid}' in u and 'intent=analysis' in u, timeout=10000)
        assert document_captures.run_once() is True
        assert WorkspaceCapture.objects.filter(session_id=sid, state='ready').count() == 3
        expect(page.locator('#assistantCaptureChips')).to_contain_text('Highlight the September revenue peak', timeout=10000)
        expect(page.locator('#assistantCaptureChips')).to_contain_text('Compare regional trend', timeout=10000)
        session.refresh_from_db()
        assert len(session.transcript) == transcript_before

        assert errors == []
        context.close()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_presentation_slides_do_not_jitter_or_creep_in_native_frames(
    live_server,
    studio_tree,
    org_admin,
    login,
    assistant_config,
    fast_renderer,
    monkeypatch,
    settings,
    tmp_path,
):
    """Slides inside auto-sizing native iframes must keep a rock-solid width and height."""
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    studio_tree.default_report_audience = 'studio'
    studio_tree.default_analysis_audience = 'private'
    studio_tree.save(update_fields=['default_report_audience', 'default_analysis_audience'])
    Report.objects.create(studio=studio_tree, slug='revenue', name='Revenue Summary')
    StudioRepo.objects.create(
        studio=studio_tree,
        repo_url='https://github.com/owner/repository.git',
        branch='main',
        auth_method='https_token',
        token='synthetic-token',
    )

    slug = 'sla-jitter-check'
    root, reports_tree = git_trees()
    proof = copy.deepcopy(PROOF)
    proof.update(root_tree=root['sha'], reports_tree=reports_tree['sha'], path=f'reports/{slug}')
    monkeypatch.setattr(
        remote_verify_process,
        'run',
        lambda value, **kw: {'state': 'success', 'proof': copy.deepcopy(proof)},
    )

    def transport(value, *, alive):
        assert alive() and not connection.in_atomic_block
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {
                'repository_node': 'R_12', 'repository_number': 12, 'ref_node': 'REF_12_main',
                'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports_tree,
            }}
        return successful(value['request'])

    monkeypatch.setattr(publisher_process, 'run', transport)

    wide_buf = io.BytesIO()
    Image.new('RGB', (960, 480), 'teal').save(wide_buf, format='PNG')
    tall_buf = io.BytesIO()
    Image.new('RGB', (720, 640), 'navy').save(tall_buf, format='PNG')

    cap_paths = []
    for name, raw_bytes in (('rev', wide_buf.getvalue()), ('sla', tall_buf.getvalue())):
        p = tmp_path / f'{name}.trellum-capture.json'
        p.write_text(
            json.dumps({
                'format': 'trellum-analysis-capture',
                'version': 1,
                'image': {'mime_type': 'image/png', 'data_base64': base64.b64encode(raw_bytes).decode('ascii')},
                'source': {
                    'report_slug': 'revenue',
                    'report_name': 'Revenue Summary',
                    'url': None,
                    'component_id': f'fw_{name}',
                    'component_title': f'{name.upper()} chart',
                    'captured_at': '2026-10-07T10:00:00Z',
                    'source_built_at': None,
                    'filters': {'region': 'North'},
                },
            }),
            encoding='utf-8',
        )
        cap_paths.append(p)

    base = f'{live_server.url}/s/{studio_tree.org.slug}/{studio_tree.slug}'
    client = login(org_admin)

    def measure_slide_stability(page, iframe_selector):
        iframe_loc = page.locator(iframe_selector)
        expect(iframe_loc).to_be_visible(timeout=15000)
        frame = iframe_loc.content_frame
        toc_links = frame.locator('.fw-presentation-toc a')
        expect(toc_links).to_have_count(4, timeout=15000)

        pres_widths = []
        controls_lefts = []
        for idx in range(4):
            toc_links.nth(idx).click()
            expect(frame.locator('.fw-presentation-position')).to_contain_text(f'Slide {idx + 1} of 4')
            imgs = frame.locator('.fw-slide:visible img')
            for img_idx in range(imgs.count()):
                expect(imgs.nth(img_idx)).to_have_js_property('complete', True, timeout=15000)

            def snap():
                frame_metrics = frame.locator('body').evaluate("""() => {
                    const pres = document.querySelector('.fw-presentation');
                    const slide = Array.from(document.querySelectorAll('.fw-slide')).find(el => !el.hidden);
                    const ctrl = document.querySelector('.fw-presentation-controls');
                    const sr = slide.getBoundingClientRect();
                    return {
                        presWidth: pres.getBoundingClientRect().width,
                        controlsLeft: ctrl.getBoundingClientRect().left,
                        slideBox: { x: sr.left, y: sr.top, width: sr.width, height: sr.height },
                    };
                }""")
                host_metrics = page.evaluate("""(sel) => {
                    const el = document.querySelector(sel);
                    return {
                        iframeHeight: el ? el.getBoundingClientRect().height : 0,
                        overflow: document.documentElement.scrollWidth > window.innerWidth,
                    };
                }""", iframe_selector)
                return {**frame_metrics, **host_metrics}

            t0 = snap()
            page.wait_for_timeout(450)
            t1 = snap()
            assert abs(t1['presWidth'] - t0['presWidth']) <= 1.0, (idx, t0, t1)
            assert abs(t1['slideBox']['width'] - t0['slideBox']['width']) <= 1.0, (idx, t0, t1)
            assert abs(t1['slideBox']['height'] - t0['slideBox']['height']) <= 1.0, (idx, t0, t1)
            assert abs(t1['controlsLeft'] - t0['controlsLeft']) <= 1.0, (idx, t0, t1)
            assert abs(t1['iframeHeight'] - t0['iframeHeight']) <= 1.0, (idx, t0, t1)
            assert not t0['overflow'] and not t1['overflow'], (idx, t0, t1)
            pres_widths.append(t1['presWidth'])
            controls_lefts.append(t1['controlsLeft'])

        assert max(pres_widths) - min(pres_widths) <= 1.0, pres_widths
        assert max(controls_lefts) - min(controls_lefts) <= 1.0, controls_lefts

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={'width': 1440, 'height': 900})
        context.add_cookies([{'name': k, 'value': c.value, 'url': live_server.url} for k, c in client.cookies.items()])
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))

        page.goto(base + '/chat?intent=analysis')
        expect(page.locator('#assistantAttachEvidence')).to_be_visible(timeout=15000)

        for cap_path in cap_paths:
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/captures')):
                page.locator('#assistantCaptureFile').set_input_files(str(cap_path))
            assert document_captures.run_once() is True

        chips = page.locator('#assistantCaptureChips .assistant-capture-chip')
        expect(chips).to_have_count(2, timeout=15000)
        for i in range(2):
            expect(chips.nth(i)).to_have_attribute('data-capture-state', 'ready', timeout=15000)

        sid = int(page.evaluate('new URL(location.href).searchParams.get("conversation")'))
        from apps.assistant.document_models import WorkspaceCapture
        from apps.assistant.models import AssistantSession
        session = AssistantSession.objects.get(pk=sid)
        cap_ids = [chips.nth(i).get_attribute('data-capture-id') for i in range(2)]
        stems = [WorkspaceCapture.objects.get(pk=cid).stem_hint for cid in cap_ids]

        slides_yaml = (
            "version: 1\n"
            "slides:\n"
            "  - id: intro\n"
            "    layout: title\n"
            "    title: Regional SLA Stability Review\n"
            "    text: Executive readout of regional delays and hub handoff queues.\n"
            "  - id: delays\n"
            "    layout: image-text\n"
            "    title: Regional Delay Trends\n"
            "    text: North orders peaked sharply in September.\n"
            f"    image: evidence/{stems[0]}.png\n"
            "    alt: Regional delay chart\n"
            "  - id: handoffs\n"
            "    layout: image-text\n"
            "    title: Hub Handoff Bottleneck\n"
            "    text: Carrier handoffs averaged 4.82h in the North hub.\n"
            f"    image: evidence/{stems[1]}.png\n"
            "    alt: Hub handoff chart\n"
            "  - id: actions\n"
            "    layout: text\n"
            "    title: Recommended Actions\n"
            "    text: Rebalance carrier pickups before cutoff.\n"
        )
        box = make_box(studio_tree, org_admin, session=session)
        saved = json.loads(tools.execute(box, 'create_private_source', {
            'files': [
                {
                    'path': f'reports/{slug}/report.yaml',
                    'content': (
                        f'kind: analysis\nformat: presentation\npresentation_view: slides\n'
                        f'slug: {slug}\nname: SLA Jitter Check\nauthor: Analytics\n'
                    ),
                },
                {'path': f'reports/{slug}/slides.yaml', 'content': slides_yaml},
            ],
            'capture_ids': cap_ids,
        }))
        turns.release(session)
        assert document_preview.run_once() is True

        page.reload()
        ensure_work_overview(page)
        page.locator(f'#privateWorkList li[data-work="{saved["work_id"]}"] button.assistant-work-open').click()
        expect(page.locator('#privateReportFrame[data-native-fit="true"] iframe')).to_be_visible(timeout=15000)

        # Verify rock-solid geometry inside AI Workspace iframe
        measure_slide_stability(page, '#privateReportFrame iframe')

        # Publish and verify rock-solid geometry on the published /r/<slug>/ page
        page.locator('#privateReportKeep').click()
        expect(page.locator('#privateReportKeep')).to_have_text('Kept this version', timeout=10000)
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/review')):
            page.locator('#publicationReviewOpen').click()
        assert document_preview.run_once() is True
        assert review_preparation.process_next() is True
        expect(page.locator('#compactStatus')).to_have_text('Ready for your approval.', timeout=15000)
        page.locator('#compactApproval').check()
        page.locator('#compactPublish').click()
        expect(page.locator('#compactStatus')).to_contain_text('Waiting to publish', timeout=15000)
        assert flow_worker.process_next() is True
        activation.process_next()
        expect(page.locator('#compactStatus')).to_have_text('Analysis published', timeout=15000)
        page.locator('#compactOpen').click()

        page.wait_for_url(f'**/r/{slug}/', timeout=15000)
        expect(page.locator('[data-native-frame][data-native-fit="true"] iframe')).to_be_visible(timeout=15000)
        measure_slide_stability(page, '[data-native-frame] iframe')

        assert errors == []
        context.close()
        browser.close()
