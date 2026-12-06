"""Async metadata delivery through the real overview and preparation worker."""
import os
from pathlib import Path
import uuid

import pytest
from playwright.sync_api import expect

from apps.assistant import private_preview as previews
from apps.assistant.preview_models import PreviewPreparation, PreparedPreview
from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate, installed_package, trusted_install, fast_renderer  # noqa: F401


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('phone', [False, True])
def test_delayed_completion_reconciles_without_write_or_navigation(author_workspace_browser, fast_renderer, phone):
    page, base, old, turns, errors = author_workspace_browser
    if phone:
        page.set_viewport_size({'width': 390, 'height': 844})
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    item = synthetic_candidate(ctx)
    job = previews.admit(item[2], idempotency_key=uuid.uuid4().hex, **ctx)
    reads, writes = [], []
    page.on('request', lambda r: writes.append(r.url) if r.method == 'POST' else None)
    page.on('response', lambda r: reads.append(r.url) if '/work?page=' in r.url else None)
    page.goto(base + f'/chat?conversation={old.pk}')
    row = page.locator(f'#privateWorkList li[data-work="{item[0].pk}"]')
    expect(row).to_contain_text('Report draft')
    page.locator('#assistantInput').fill('Retain this unsent draft')
    toggle = page.locator('[data-console-toggle]')
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    row.locator('summary').click()
    expect(row.locator('details')).to_have_attribute('open', '')
    row.locator('summary').focus()
    assert previews.run_once()
    expect(row.locator('.assistant-work-open')).to_contain_text('Synthetic revenue preview')
    expect(row.locator('details')).to_have_attribute('open', '')
    expect(row.locator('summary')).to_be_focused()
    expect(page.locator('#assistantInput')).to_have_value('Retain this unsent draft')
    expect(page.locator('#privateReportPane')).to_be_hidden()
    assert page.locator('#privateReportFrame iframe').count() == 0
    settled = len(reads)
    page.wait_for_timeout(2200)
    assert len(reads) == settled  # terminal idle conversations stop reconciling
    row.locator('summary').click()
    row.locator('.assistant-work-open').click()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('#privateReportPrepare')).to_be_hidden()
    assert PreviewPreparation.objects.count() == 1 and PreparedPreview.objects.count() == 1
    assert writes == [] and turns == [] and errors == []
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-ready-reconciliation'))
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / ('ready-phone.png' if phone else 'ready-desktop.png')))


@pytest.mark.django_db(transaction=True)
def test_synthetic_stream_admission_reconciles_at_normal_worker_boundary(author_workspace_browser, fast_renderer, monkeypatch):
    from apps.core.demo_chat import scenario
    from apps.assistant import llm, analysis_receipts, analysis_candidates, analysis_controller, candidate_access
    page, base, old, turns, errors = author_workspace_browser
    # Only the disposable-profile guards and marked receipt decoder are test
    # adapters. Use the actual synthetic stream/candidate and normal worker.
    monkeypatch.setattr(scenario, 'guard', lambda: None)
    monkeypatch.setattr(scenario, 'scoped', lambda toolbox: dict(
        studio=toolbox.studio, actor=toolbox.actor, session=toolbox.session))
    original = analysis_receipts.decode
    def decode(value):
        value = dict(value)
        assert value.pop('_chat_review314') == scenario.MARKER
        return original(value)
    for consumer in (analysis_receipts, analysis_candidates, analysis_controller, candidate_access):
        monkeypatch.setattr(consumer, 'decode', decode)
    monkeypatch.setattr(llm, 'stream_turn', scenario.stream)
    from apps.orgs.models import OrgMembership, OrgAssistantConfig
    from apps.core import roles
    OrgMembership.objects.filter(org=old.org, user=old.user).update(role=roles.ORG_ADMIN)
    OrgAssistantConfig.objects.filter(org=old.org).update(actions_enabled=True)
    page.reload()
    expect(page.locator('#assistantInput')).to_be_enabled()
    page.locator('#assistantInput').fill('Create a sales report')
    page.locator('#assistantSend').click()
    expect(page.locator('#assistantMessages')).to_contain_text('Regional sales is prepared')
    row = page.locator('#privateWorkList li[data-work]')
    expect(row).to_contain_text('Report draft')
    jobs = list(PreviewPreparation.objects.values_list('pk', flat=True))
    assert len(jobs) == 1
    assert previews.run_once()
    expect(row.locator('.assistant-work-open')).to_contain_text('Regional sales')
    expect(page.locator('#privateReportPane')).to_be_hidden()
    assert list(PreviewPreparation.objects.values_list('pk', flat=True)) == jobs
    assert errors == [] and turns == []


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_pending_metadata_visibility_switch_stale_and_revocation(author_workspace_browser, fast_renderer):
    from apps.orgs.models import OrgMembership
    page, base, old, turns, errors = author_workspace_browser
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    item = synthetic_candidate(ctx)
    previews.admit(item[2], idempotency_key=uuid.uuid4().hex, **ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#privateWorkList li')).to_have_count(1)
    reads = []
    page.on('request', lambda r: reads.append(r.url) if '/work?page=' in r.url else None)
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>true}); document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(2200)
    assert reads == []
    delayed = []
    def hold(route):
        delayed.append(route)
        page.evaluate('window.heldMetadata = true')
    page.route('**/sessions/*/work?*', hold)
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>false}); document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_function("window.heldMetadata === true")
    assert delayed
    page.locator('#chatNew').click()
    for route in delayed:
        route.fulfill(response=route.fetch())
    page.unroute('**/sessions/*/work?*', hold)
    page.wait_for_timeout(1200)
    expect(page.locator('#privateWorkList li')).to_have_count(0)
    assert 'conversation=' not in page.url
    page.goto(base + f'/chat?conversation={old.pk}')
    expect(page.locator('#privateWorkList li')).to_have_count(1)
    OrgMembership.objects.filter(org=old.org, user=old.user).delete()
    expect(page.locator('#privateWorkList li')).to_have_count(0)
    page.wait_for_timeout(1200)
    assert errors == [] and turns == []


@pytest.mark.django_db(transaction=True)
def test_open_admitted_preview_waits_without_repeat_prepare(author_workspace_browser, fast_renderer):
    page, base, old, turns, errors = author_workspace_browser
    ctx = dict(studio=old.studio, actor=old.user, session=old)
    item = synthetic_candidate(ctx)
    previews.admit(item[2], idempotency_key=uuid.uuid4().hex, **ctx)
    page.goto(base + f'/chat?conversation={old.pk}')
    row = page.locator(f'#privateWorkList li[data-work="{item[0].pk}"]')
    row.locator('.assistant-work-open').click()
    expect(page.locator('#privateReportStatus')).to_have_text('Preparing native report…')
    expect(page.locator('#privateReportPrepare')).to_be_hidden()
    assert previews.run_once()
    iframe = page.locator('#privateReportFrame iframe')
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    synthetic_candidate(ctx, revision=item[1], title='Later output')
    later = list(previews.overview(**ctx).object_list)[0]['candidate']
    previews.admit(later, idempotency_key=uuid.uuid4().hex, **ctx)
    page.locator('#privateReportKeep').click()
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    item[0].refresh_from_db()
    pin = (item[0].kept_revision_id, item[0].kept_preview_id)
    # An explicit preview version still opens its exact output while a newer
    # preparation is pending, without waiting for or restarting that work.
    expect(row.locator('.assistant-work-badge')).to_have_text('Changed')
    row.locator('summary').click()
    row.get_by_role('button', name='Open preview v1', exact=True).click()
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('#privateReportKeep')).to_have_text('Kept this version')
    assert PreviewPreparation.objects.filter(state='accepted').count() == 1
    frame = iframe.element_handle()
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Draft beside exact kept frame')
    page.locator('#privateOverlayClose').click()
    # A second admitted candidate for this source must not replace a displayed
    # exact output or move the persisted pin while metadata catches up.
    expect(row.locator('.assistant-work-open')).to_contain_text('Synthetic revenue preview')
    assert previews.run_once()
    expect(row.locator('.assistant-work-open')).to_contain_text('Later output')
    assert frame.evaluate('(node) => node.isConnected')
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    expect(page.locator('#assistantInput')).to_have_value('Draft beside exact kept frame')
    item[0].refresh_from_db()
    assert (item[0].kept_revision_id, item[0].kept_preview_id) == pin
    assert errors == []
