"""Synthetic expired preview through the existing shared Chat notice surface."""
import os
from pathlib import Path

import pytest
from django.utils import timezone
from playwright.sync_api import expect

from apps.assistant import generated_data_retention as expiry
from apps.assistant.tests.test_workspace_browser import workspace_browser  # noqa: F401
from apps.assistant.tests.test_private_preview_browser import open_navigation, row
from apps.assistant.tests.test_generated_data_retention import aged, copies


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('viewport', [
    (1600, 900), pytest.param((390, 844), marks=pytest.mark.heavy),
])
def test_expired_preview_keeps_history_source_and_exact_keep_reference(workspace_browser, viewport, monkeypatch):
    page, base, session, turns, errors = workspace_browser
    context = dict(studio=session.studio, actor=session.user, session=session)
    policy = expiry.Policy('synthetic-browser', 7, timezone.now())
    monkeypatch.setattr(expiry, '_effective_policy', lambda org: policy)
    source, revision, candidate = aged(context)
    _, output, _ = copies(context, source, revision, candidate)
    assert expiry.sweep_page(org_id=session.org_id)['payload_rows'] == 3
    page.set_viewport_size(dict(width=viewport[0], height=viewport[1]))
    page.goto(base + f'/chat?conversation={session.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    open_navigation(page)
    row(page, (source, revision, candidate)).locator('.assistant-work-open').click()
    expect(page.locator('#privateReportStatus')).to_have_text('Generated data expired. Your source is saved.')
    expect(page.locator('#privateReportPrepare')).to_be_hidden()
    expect(page.locator('#privateReportKeep')).to_be_hidden()
    expect(page.locator('#privateReportFrame iframe')).to_have_count(0)
    assert page.locator('body').evaluate('(n) => n.scrollWidth <= innerWidth')
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Draft stays after generated data expires')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    assert not turns and not errors
    source.refresh_from_db()
    assert source.kept_revision_id == revision.pk and source.kept_preview_id == output.pk
    if os.environ.get('TRELLUM_UI_ARTIFACTS'):
        target = Path(os.environ['TRELLUM_UI_ARTIFACTS'])
        target.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(target / f'expired-preview-{viewport[0]}.png'))
