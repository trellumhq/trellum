"""Synthetic current-admin policy journey, preserving shared-save drafts."""
import os
from pathlib import Path
import pytest
from django.db import connection
from playwright.sync_api import sync_playwright, expect
from apps.assistant.models import RetentionImpact, AssistantSession
from datetime import timedelta
from django.utils import timezone
from apps.assistant.retention_impact import tick


def exercise(live_server, login, org_admin, org, monkeypatch, tmp_path, mobile=False):
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    session = AssistantSession.objects.create(org=org, user=org_admin, purpose='portal', state={'transcript': []})
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now()-timedelta(days=90))
    client = login(org_admin)
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', tmp_path))
    artifacts.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={'width':390 if mobile else 1600,'height':844 if mobile else 900})
        context.add_cookies([{'name': name, 'value': cookie.value, 'url': live_server.url} for name,cookie in client.cookies.items()])
        page = context.new_page()
        errors=[]
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(f'{live_server.url}/orgs/{org.slug}/settings/assistant')
        page.locator('#id_inactive_chat_days').fill('30')
        page.locator('#chatRetentionForm button').click()
        expect(page.locator('#retentionImpact')).to_be_visible()
        job=RetentionImpact.objects.get(org=org)
        # A durable preparation is reopened, never admitted again, after reload.
        page.reload()
        expect(page.locator('#retentionImpact')).to_be_visible()
        assert RetentionImpact.objects.filter(org=org).count() == 1
        page.locator('#id_model').fill('unsaved neighboring provider draft')
        page.locator('#id_chat_limit').fill('217')
        if mobile:
            observed=[]
            page.on('request', lambda request: observed.append(request.url) if '/settings/chat-retention/'+str(job.pk) in request.url else None)
            page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,get:()=>true}); document.dispatchEvent(new Event('visibilitychange'))")
            before=len(observed)
            page.wait_for_timeout(2500)  # Heavy timing check: no hidden-tab poll.
            assert len(observed)==before
            page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,get:()=>false}); document.dispatchEvent(new Event('visibilitychange'))")
        tick(job.pk)
        expect(page.locator('#retentionConfirmForm button')).to_be_enabled(timeout=15000)
        expect(page.locator('#retentionConfirmForm input[name=impact_id]')).to_have_value(str(job.pk))
        expect(page.locator('#retentionImpactNotice')).to_contain_text('Measured chat storage:')
        expect(page.locator('#retentionImpactNotice')).to_contain_text('not report files or disk space')
        expect(page.locator('#retentionImpactCounts li')).to_have_count(4)
        expect(page.locator('#id_model')).to_have_value('unsaved neighboring provider draft')
        expect(page.locator('#id_chat_limit')).to_have_value('217')
        page.locator('#retentionConfirmForm input[type=checkbox]').check()
        if mobile:
            assert page.locator('#retentionConfirmForm .ui-check-row').bounding_box()['height'] >= 44
        confirmations=[]
        page.on('request',lambda request: confirmations.append(request.url) if request.method=='POST' and request.url.endswith('/chat-retention/confirm') else None)
        page.once('dialog', lambda dialog: dialog.dismiss())
        page.locator('#retentionConfirmForm button').click()
        org.refresh_from_db()
        assert org.pending_chat_retention is None and confirmations==[]
        label='mobile' if mobile else 'desktop'
        for theme in ['light','dark']:
            page.evaluate("theme => { localStorage.setItem('mgmt-theme',theme); document.documentElement.setAttribute('data-mgmt-theme',theme); document.documentElement.setAttribute('data-theme',theme); }",theme)
            page.locator('#retentionImpact').evaluate("element => window.scrollTo({top: scrollY + element.getBoundingClientRect().top - 72, behavior: 'instant'})")
            page.screenshot(path=str(artifacts/f'preview-{label}-{theme}.png'))
        page.once('dialog', lambda dialog: dialog.accept())
        page.locator('#retentionConfirmForm button').click()
        expect(page.locator('#chat-retention-summary')).to_contain_text('Pending policy')
        expect(page.locator('#id_model')).to_have_value('unsaved neighboring provider draft')
        expect(page.locator('#id_chat_limit')).to_have_value('217')
        for theme in ['light','dark']:
            page.evaluate("theme => { document.documentElement.setAttribute('data-mgmt-theme',theme); document.documentElement.setAttribute('data-theme',theme); }",theme)
            page.locator('#chat-retention-summary').scroll_into_view_if_needed()
            page.screenshot(path=str(artifacts/f'pending-{label}-{theme}.png'))
        page.get_by_role('button',name='Cancel pending inactivity change').click()
        expect(page.locator('#chat-retention-summary')).not_to_contain_text('Pending policy')
        if not mobile:
            # New estimates never inherit consent, and a direct policy save
            # removes the obsolete estimate and cancellation action.
            page.locator('#id_inactive_chat_days').fill('15')
            page.locator('#chatRetentionForm button').click()
            expect(page.locator('#retentionImpact')).to_be_visible()
            next_job = RetentionImpact.objects.filter(org=org).latest('created_at')
            assert next_job.pk != job.pk
            tick(next_job.pk)
            expect(page.locator('#retentionConfirmForm button')).to_be_enabled(timeout=15000)
            expect(page.locator('#retentionConfirmForm input[type=checkbox]')).not_to_be_checked()
            page.locator('#retentionConfirmForm input[type=checkbox]').check()
            page.locator('#id_inactive_chat_days').fill('365')
            page.locator('#chatRetentionForm button').click()
            expect(page.locator('#retentionImpact')).to_be_hidden()
            expect(page.locator('#retentionCancelForm')).to_be_hidden()
            expect(page.locator('#chat-retention-summary')).to_contain_text('365 days')
            page.locator('#id_inactive_chat_days').fill('30')
            page.locator('#chatRetentionForm button').click()
            expect(page.locator('#retentionImpact')).to_be_visible()
            latest = RetentionImpact.objects.filter(org=org).latest('created_at')
            tick(latest.pk)
            expect(page.locator('#retentionConfirmForm button')).to_be_enabled(timeout=15000)
            expect(page.locator('#retentionConfirmForm input[type=checkbox]')).not_to_be_checked()
            expect(page.locator('#id_model')).to_have_value('unsaved neighboring provider draft')
            expect(page.locator('#id_chat_limit')).to_have_value('217')
        # Lost write response is never replayed by the shared handler.
        writes=[]
        def lose(route):
            writes.append(route.request.method)
            route.abort('failed')
        page.route('**/settings/chat-retention/change', lose)
        page.locator('#id_inactive_chat_days').fill('15')
        page.locator('#chatRetentionForm button').click()
        expect(page.locator('#chatRetentionForm')).to_contain_text('unknown')
        assert writes==['POST']
        for theme in ['light','dark']:
            page.evaluate("theme => { document.documentElement.setAttribute('data-mgmt-theme',theme); document.documentElement.setAttribute('data-theme',theme); }",theme)
            page.locator('#chatRetentionForm').scroll_into_view_if_needed()
            page.screenshot(path=str(artifacts/f'error-{label}-{theme}.png'))
        if not mobile:
            from apps.core import roles
            from apps.orgs.models import OrgMembership
            OrgMembership.objects.filter(org=org, user=org_admin).update(role=roles.ORG_MEMBER)
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            expect(page.locator('#retentionImpactStatus')).to_contain_text('no longer available')
            expect(page.locator('#retentionImpactCounts')).to_be_hidden()
            expect(page.locator('#retentionConfirmForm button')).to_be_disabled()
        assert errors==[]
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_policy_chromium(live_server,login,org_admin,org,monkeypatch,tmp_path):
    exercise(live_server,login,org_admin,org,monkeypatch,tmp_path)


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_policy_mobile(live_server,login,org_admin,org,monkeypatch,tmp_path):
    exercise(live_server,login,org_admin,org,monkeypatch,tmp_path,mobile=True)
