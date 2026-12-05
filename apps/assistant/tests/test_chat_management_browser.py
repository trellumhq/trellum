"""Ordinary Chromium management journey; no model or execution calls."""
import os
from pathlib import Path

import pytest
from django.db import connection
from playwright.sync_api import sync_playwright, expect

from apps.assistant.models import AssistantSession


def exercise(live_server, login, org_admin, org, studio_tree, monkeypatch, tmp_path, *, mobile=False):
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    for index in range(27):
        AssistantSession.objects.create(user=org_admin, org=org, studio=studio_tree,
            purpose='workspace', title=f'Synthetic saved question {index:02d}')
    client = login(org_admin)
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', os.environ.get('TRELLUM_TEST_ARTIFACTS', tmp_path)))
    artifacts.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={'width': 390 if mobile else 1600, 'height': 844 if mobile else 900})
        context.add_cookies([{'name': name, 'value': cookie.value, 'url': live_server.url} for name, cookie in client.cookies.items()])
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        url = f'{live_server.url}/orgs/{org.slug}/my-chats'
        page.goto(url)
        expect(page.locator('h1:visible, [data-console-page-title]:visible').filter(has_text='Manage my chats').first).to_be_visible()
        expect(page.locator('tbody tr')).to_have_count(25)
        page.get_by_role('link', name='Next →').click()
        expect(page.locator('tbody tr')).to_have_count(2)
        search = page.get_by_role('searchbox', name='Search my chats')
        search.fill('question 05')
        page.wait_for_url(url + '?q=question+05', wait_until='commit')
        expect(page.locator('tbody tr')).to_have_count(1)
        expect(page.locator('tbody')).to_contain_text('Synthetic saved question 05')
        for theme in ('light', 'dark'):
            page.evaluate("theme => { localStorage.setItem('mgmt-theme', theme); }", theme)
            page.reload()
            expect(page.locator('tbody tr')).to_have_count(1)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.screenshot(path=str(artifacts / f'management-{"mobile" if mobile else "desktop"}-{theme}.png'))
        page.get_by_role('link', name='Review deletion', exact=True).click()
        expect(page.locator('h1:visible, [data-console-page-title]:visible').filter(has_text='Review chat deletion').first).to_be_visible()
        expect(page.locator('[data-console-loading]')).to_have_count(0)
        page.screenshot(path=str(artifacts / f'deletion-review-{"mobile" if mobile else "desktop"}.png'))
        page.get_by_role('link', name='Cancel', exact=True).click()
        assert AssistantSession.objects.filter(user=org_admin).count() == 27
        page.get_by_role('searchbox', name='Search my chats').fill('question 05')
        page.wait_for_url(url + '?q=question+05', wait_until='commit')
        expect(page.locator('tbody tr')).to_have_count(1)
        page.get_by_role('link', name='Review deletion', exact=True).click()
        page.get_by_role('checkbox', name='I reviewed this chat').check()
        page.get_by_role('button', name='Delete chat', exact=True).click()
        expect(page.locator('h1:visible, [data-console-page-title]:visible').filter(has_text='Manage my chats').first).to_be_visible()
        assert AssistantSession.objects.filter(user=org_admin).count() == 26
        page.goto(f'{live_server.url}/orgs/{org.slug}/settings/assistant')
        provider_draft = page.locator('#id_model')
        provider_draft.fill('unsaved synthetic model')
        page.locator('#id_chat_limit').fill('17')
        page.get_by_role('button', name='Save storage settings', exact=True).click()
        expect(page.locator('#id_storage_revision')).to_have_value('17')
        expect(provider_draft).to_have_value('unsaved synthetic model')
        org.refresh_from_db()
        assert org.chat_limit == 17
        page.locator('#storage-history').evaluate("node => window.scrollTo({top: node.getBoundingClientRect().top + scrollY - 72, behavior: 'instant'})")
        page.wait_for_function("document.querySelector('#chat-storage-title').getBoundingClientRect().top >= 56")
        page.screenshot(path=str(artifacts / f'storage-settings-{"mobile" if mobile else "desktop"}.png'))
        from apps.alerts.models import AlertRule, AlertRun
        from apps.reports.models import Report
        report = Report.objects.create(studio=studio_tree, slug='synthetic-alert-report', present_in_scan=True)
        rule = AlertRule.objects.create(org=org, studio=studio_tree, report=report,
            name='Synthetic alert', instructions='Synthetic instructions', created_by=org_admin)
        run = AlertRun.objects.create(rule=rule, decision='alert', title='Synthetic alert evaluation')
        entry = f'{live_server.url}/s/{org.slug}/{studio_tree.slug}/assistant/from-alert/{run.pk}'
        # Capacity cannot create a row from either a GET or a submitted entry.
        page.goto(entry)
        assert AssistantSession.objects.filter(user=org_admin).count() == 26
        page.get_by_role('button', name='Open alert chat', exact=True).click()
        expect(page.get_by_role('link', name='Manage my chats', exact=True).last).to_be_visible()
        assert AssistantSession.objects.filter(user=org_admin).count() == 26
        org.chat_limit = 30
        org.save(update_fields=['chat_limit'])
        for _ in range(2):
            page.goto(entry)
            with page.expect_response(lambda response: response.request.method == 'POST' and response.url == entry) as opened:
                page.get_by_role('button', name='Open alert chat', exact=True).click()
            assert opened.value.status == 302
        assert AssistantSession.objects.filter(user=org_admin).count() == 27
        assert errors == []
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_management_chromium(live_server, login, org_admin, org, studio_tree, monkeypatch, tmp_path):
    exercise(live_server, login, org_admin, org, studio_tree, monkeypatch, tmp_path)


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_management_mobile(live_server, login, org_admin, org, studio_tree, monkeypatch, tmp_path):
    exercise(live_server, login, org_admin, org, studio_tree, monkeypatch, tmp_path, mobile=True)
