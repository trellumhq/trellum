# ruff: noqa: F401,F811
"""Legacy-history Chromium vertical journey; synthetic stopped build, package and Git boundary."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.utils import timezone
from django.test import Client
from playwright.sync_api import expect

from apps.assistant.tests.repository_fixtures import ready_repo
from apps.assistant import native_activation, private_preview, publication_operations, publisher_process, source_review
from apps.assistant.models import PublicationOperation
from apps.assistant.disclosure_models import PublicationDisclosureIntent
from apps.assistant.tests.test_workspace_browser import open_publication_review, ensure_work_overview
from apps.assistant.tests.test_publication_flow_browser import (
    workspace_browser, backend, fast_renderer, installed_package, trusted_install,
    action_authority, executed, source_context, git_base, make_review, PROOF, successful,
)
from apps.reports.models import Report
from apps.studios.models import StudioMembership
from trellum.preview import export_preview
from trellum.testing.test_native_preview import synthetic_context


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mobile,cancel_availability', [(False, False), pytest.param(True, False, marks=pytest.mark.heavy), (False, True), (False, 'expiry')])
def test_explicit_availability_lost_ack_and_second_viewer(workspace_browser, backend, fast_renderer,
        monkeypatch, mobile, cancel_availability, member, login, settings, tmp_path):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    page, base, chat, turns, errors = workspace_browser
    StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='developer')
    StudioMembership.objects.create(user=member, studio=chat.studio, role='viewer')
    ctx = dict(studio=chat.studio, actor=chat.user, session=chat)
    backend[1].output = export_preview(synthetic_context())
    def controller():
        try:
            return executed(ctx, backend)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        source, revision, candidate = pool.submit(controller).result(timeout=20)
    repo = ready_repo(studio=chat.studio, repo_url='https://github.com/owner/repository.git',
        auth_method='https_token', token='synthetic-token')
    prep = private_preview.admit(candidate, idempotency_key='activation-browser', **ctx)
    assert private_preview.run_once()
    root, reports = git_base()
    with patch.dict(PROOF, root_tree=root['sha'], reports_tree=reports['sha']):
        old = make_review((ctx, source, revision, candidate, repo, prep), confirm=False)
        review = source_review.create_review(source, revision, selected_paths=[f['path'] for f in old.content['manifest']],
            slug='fresh', candidate=candidate, verification=old.content['remote_verification']['id'],
            audience={'audience': 'studio', 'grants': []}, **ctx)
    # Seed historical exact-file authority before opening the legacy controller.
    assert source_review.confirm_disclosure(review, displayed_digest=review.digest, **ctx)['confirmed']
    calls = []
    def transport(value, *, alive):
        assert alive()
        calls.append(value['mode'])
        if value['mode'] == 'observe':
            return {'state': 'success', 'proof': {'repository_node': 'R_12', 'repository_number': 12,
                'ref_node': 'REF_12_main', 'qualified_ref': 'refs/heads/main', 'expected_parent': PROOF['base'],
                'root': root, 'reports': reports}}
        if value['mode'] == 'publish':
            from apps.assistant.publisher_http import Refused
            raise Refused()
        return successful(value['request'])
    monkeypatch.setattr(publisher_process, 'run', transport)
    page.set_viewport_size({'width': 390 if mobile else 1600, 'height': 844 if mobile else 900})
    artifacts = Path(os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path))
    size = '390x844' if mobile else '1600x900'
    def capture(state):
        page.screenshot(path=str(artifacts / f'native-{state}-{size}.png'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.goto(base + f'/chat?conversation={chat.pk}')
    page.locator('#assistantInput').fill('Unsent private draft survives availability')
    ensure_work_overview(page)
    open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{source.pk}"]'))
    # Exact-file history never grants combined save-and-activate approval.
    assert not PublicationDisclosureIntent.objects.exists()
    expect(page.locator('#publicationFiles button')).to_have_count(3, timeout=15000)
    expect(page.locator('#publicationPublish')).to_be_enabled()
    page.locator('#publicationPublish').click()
    expect(page.locator('#publicationStatus')).to_contain_text('Queued')
    publication_operations.process_next()
    expect(page.locator('#publicationStatus')).to_contain_text('unconfirmed', timeout=15000)
    capture('unconfirmed')
    PublicationOperation.objects.update(next_at=timezone.now())
    publication_operations.process_next()
    expect(page.locator('#publicationStatus')).to_have_text('In repository · not live', timeout=15000)
    expect(page.locator('#publicationMakeAvailable')).to_be_enabled()
    page.locator('#publicationMakeAvailable').scroll_into_view_if_needed()
    capture('published')
    if cancel_availability == 'expiry':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE assistant_sourcereview SET expires_at=%s WHERE id=%s', [timezone.now(), review.pk])
        page.locator('#publicationClose').click()
        open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{source.pk}"]'))
        expect(page.locator('#publicationMakeAvailable')).to_be_visible()
        expect(page.locator('#publicationMakeAvailable')).to_be_disabled()
        expect(page.locator('#publicationAvailability')).to_contain_text('original valid review')
        capture('review-expired')
        return
    posts = []
    def lose(route):
        posts.append(route.request.url)
        route.fetch()
        route.abort('failed')
    page.route('**/publication-operations/*/make-available', lose)
    page.locator('#publicationMakeAvailable').click()
    expect(page.locator('#publicationStatus')).to_have_text('Making report available…', timeout=15000)
    capture('accepted')
    if cancel_availability:
        page.locator('#publicationCancelAvailability').click()
        expect(page.locator('#publicationStatus')).to_have_text('In repository · not live', timeout=15000)
        native_activation.process_next()
        from apps.reports.native_models import NativeReportArtifact
        assert not NativeReportArtifact.objects.exists()
        assert not native_activation.Output.objects.exists()
        capture('cancelled')
        return
    native_activation.process_next()
    expect(page.locator('#publicationStatus')).to_have_text('Available in portal', timeout=15000)
    expect(page.locator('#publicationAvailability')).to_contain_text('Studio audience. Chat stays private.')
    capture('available')
    assert len(posts) == 1 and calls == ['observe', 'observe', 'publish', 'reconcile']
    href = page.locator('#publicationOpenReport').get_attribute('href')
    ensure_work_overview(page)
    page.locator('#privateChatView').click()
    expect(page.locator('#assistantInput')).to_have_value('Unsent private draft survives availability')
    page.reload()
    ensure_work_overview(page)
    open_publication_review(page, page.locator(f'#privateWorkList li[data-work="{source.pk}"]'))
    expect(page.locator('#publicationStatus')).to_have_text('Available in portal')
    assert len(posts) == 1
    # An independent authenticated viewer receives only studio report content.
    second = page.context.browser.new_context(viewport={'width': 390 if mobile else 1600, 'height': 844 if mobile else 900})
    client = Client()
    assert client.login(username=member.email, password='pw-Str0ng-pw')
    origin = base.split('/s/')[0]
    second.add_cookies([{'name': k, 'value': v.value, 'url': origin} for k, v in client.cookies.items()])
    other = second.new_page()
    try:
        other.goto(base + '/')
        expect(other.locator('a[href*="/r/fresh/"]').first).to_be_visible(timeout=15000)
        other.locator('a[href*="/r/fresh/"]').first.click()
        expect(other.locator('[data-native-frame] iframe')).to_have_count(1, timeout=15000)
        frame = other.locator('[data-native-frame] iframe')
        assert frame.get_attribute('sandbox') == 'allow-scripts'
        assert frame.get_attribute('referrerpolicy') == 'no-referrer'
        other.screenshot(path=str(artifacts / f'native-second-viewer-{size}.png'))
        assert other.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert 'Unsent private draft' not in other.content()
        # Browser cache suspension clears delivered bytes; restoring the same
        # document must reauthorize and remount without another activation.
        frame.evaluate("node => { window.suspendedNativeFrame = node; }")
        other.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
        expect(other.locator('[data-native-frame] iframe')).to_have_count(0)
        assert other.evaluate('!window.suspendedNativeFrame.hasAttribute("srcdoc")')
        other.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(other.locator('[data-native-frame] iframe')).to_have_count(1, timeout=15000)
        assert len(posts) == 1
        if mobile:
            # Timing coverage stays in the opt-in heavy mobile journey. A
            # quiet authorization probe must preserve the mounted document.
            probe = other.wait_for_event('response', predicate=lambda response:
                response.request.method == 'HEAD' and response.url.endswith('/native-content'), timeout=20000)
            assert probe.status == 200
            expect(other.locator('[data-native-frame] iframe')).to_have_count(1)
            # A stalled read must actually abort, then recover through a new
            # authorized read. Use the real deadline in this heavy journey.
            reads, held = [], []
            def stall_once(route):
                reads.append(route.request.method)
                if len(reads) == 1:
                    held.append(route)
                else:
                    route.continue_()
            other.route('**/native-content', stall_once)
            other.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
            other.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
            expect(other.locator('[data-native-status]')).to_contain_text('Checking availability', timeout=22000)
            expect(other.locator('[data-native-frame] iframe')).to_have_count(1, timeout=22000)
            assert reads == ['GET', 'GET'] and len(held) == 1
            other.unroute('**/native-content', stall_once)
        assert other.request.get(origin + href + 'index.html').status == 403
        report = Report.objects.get(slug='fresh', studio=chat.studio)
        Report.objects.filter(pk=report.pk).update(archived_in_scan=True, present_in_scan=False)
        assert other.request.get(origin + href).status == 404
        StudioMembership.objects.filter(user=chat.user, studio=chat.studio).update(role='admin')
        page.goto(origin + href)
        expect(page.get_by_text('Hidden · administrator access only', exact=True)).to_be_visible()
        expect(page.locator('[data-native-frame] iframe')).to_have_count(1)
        capture('hidden-admin')
        Report.objects.filter(pk=report.pk).update(archived_in_scan=False, present_in_scan=True, expires_at=timezone.now())
        assert other.request.get(origin + href).status == 404
        page.reload()
        expect(page.get_by_text('Expired · administrator access only', exact=True)).to_be_visible()
        expect(page.locator('[data-native-frame] iframe')).to_have_count(1)
        capture('expired-admin')
    finally:
        second.close()
    assert turns == [] and errors == []
    connections.close_all()
