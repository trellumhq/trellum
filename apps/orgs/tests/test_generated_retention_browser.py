"""Chromium settings journey; synthetic isolated metadata and policy only."""
import os
import subprocess
from pathlib import Path
from unittest.mock import patch
from datetime import timedelta

import pytest
from django.db import connection
from django.template import Engine, RequestContext
from django.utils import timezone
from playwright.sync_api import sync_playwright, expect

from apps.orgs.models import GeneratedRetentionImpact
from apps.orgs.generated_retention_impact import tick
from apps.orgs.generated_retention import activate


def _baseline_ref():
    for ref in ('main', 'origin/main', 'HEAD'):
        result = subprocess.run(['git', 'rev-parse', '--verify', f'{ref}^{{commit}}'],
            capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def exercise(live_server, login, org_admin, org, monkeypatch, tmp_path, settings, mobile=False):
    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    settings.CLEANUP_ENABLED = True
    settings.RETENTION = {**settings.RETENTION, 'built_data_days': 0}
    client = login(org_admin)
    write_artifacts = bool(os.environ.get('TRELLUM_UI_ARTIFACTS'))
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', tmp_path))
    if write_artifacts:
        artifacts.mkdir(parents=True, exist_ok=True)
    label = 'phone' if mobile else 'desktop'
    url = f'/orgs/{org.slug}/settings/retention'
    baseline_ref = _baseline_ref() if write_artifacts else None
    baseline = None
    if baseline_ref is not None:
        response = client.get(url)
        baseline_dir = artifacts / 'main-template-fixtures'
        names = subprocess.run(['git', 'ls-tree', '-r', '--name-only', baseline_ref, 'templates/'],
            check=True, capture_output=True, text=True).stdout.splitlines()
        for name in names:
            target = baseline_dir / name.removeprefix('templates/')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.run(['git', 'show', f'{baseline_ref}:{name}'], check=True, capture_output=True).stdout)
        engine = Engine(dirs=[str(baseline_dir)], libraries=Engine.get_default().libraries,
            context_processors=Engine.get_default().context_processors)
        baseline = engine.get_template('orgs/retention.html').render(RequestContext(response.wsgi_request, response.context[0].flatten()))
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={'width':390 if mobile else 1600, 'height':844 if mobile else 900})
        context.add_cookies([{'name': name, 'value': value.value, 'url': live_server.url} for name, value in client.cookies.items()])
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        if baseline_ref is not None:
            def main_asset(route):
                from urllib.parse import urlparse
                path = urlparse(route.request.url).path.removeprefix('/static/')
                if '..' in path:
                    route.abort()
                    return
                result = subprocess.run(['git', 'show', f'{baseline_ref}:static/{path}'], capture_output=True)
                if result.returncode:
                    route.continue_()
                else:
                    import mimetypes
                    route.fulfill(status=200, body=result.stdout, content_type=mimetypes.guess_type(path)[0] or 'application/octet-stream')
            page.route('**/static/**', main_asset)
            page.route('**'+url, lambda route: route.fulfill(status=200, content_type='text/html', body=baseline))
            page.goto(live_server.url+url)
            page.screenshot(path=str(artifacts/f'main-{label}.png'), full_page=False)
            page.unroute('**'+url)
            page.unroute('**/static/**')
            page.reload()
        else:
            page.goto(live_server.url+url)
        if write_artifacts:
            page.screenshot(path=str(artifacts/f'inactive-{label}.png'), full_page=False)
        expect(page.locator('#retention-built')).to_contain_text('inactive')
        page.locator('#retention-upload-days').fill('123')
        page.locator('#retention-built-days').fill('7')
        page.locator('#generatedRetentionForm button').click()
        expect(page.locator('#generatedImpact')).to_be_visible()
        job = GeneratedRetentionImpact.objects.get(org=org)
        page.reload()
        expect(page.locator('#generatedImpact')).to_be_visible()
        assert GeneratedRetentionImpact.objects.filter(org=org).count() == 1
        page.locator('#retention-upload-days').fill('123')
        for _ in range(3):
            tick(job.pk)
        expect(page.locator('#generatedConfirmForm button')).to_be_enabled(timeout=15000)
        expect(page.locator('#generatedConfirmForm input[type=checkbox]')).not_to_be_checked()
        details = page.locator('#generatedImpactDetails')
        expect(details).to_be_visible()
        details.locator('summary').focus()
        page.keyboard.press('Enter')
        expect(page.locator('#generatedImpactDetailsNotice')).to_be_visible()
        expect(page.locator('#generatedImpactDetailsNotice')).to_contain_text('do not predict exact disk space freed')
        page.keyboard.press('Enter')
        expect(page.locator('#generatedImpactDetailsNotice')).not_to_be_visible()
        if mobile:
            assert page.locator('.generated-retention-settings summary').evaluate_all(
                'nodes => nodes.every(node => node.getBoundingClientRect().height >= 44)')
        if write_artifacts:
            page.locator('#generatedImpact').scroll_into_view_if_needed()
            page.screenshot(path=str(artifacts/f'impact-{label}.png'), full_page=False)
        page.locator('#generatedConfirmForm input[type=checkbox]').check()
        page.locator('#generatedConfirmForm button').click()
        expect(page.locator('#retention-built')).to_contain_text('scheduled')
        expect(page.locator('#retention-upload-days')).to_have_value('123')
        if write_artifacts:
            page.locator('#retention-built').scroll_into_view_if_needed()
            page.screenshot(path=str(artifacts/f'scheduled-{label}.png'), full_page=False)
        with patch('django.utils.timezone.now', return_value=job.effective_at+timedelta(seconds=1)):
            assert activate(org.pk)
        # Simulate the elapsed notice in this isolated fixture without aging the
        # browser authentication cookie by eight days.
        from apps.orgs.models import Organization
        org.refresh_from_db()
        activation = dict(org.generated_retention_activation)
        activation['effective_at'] = (timezone.now()-timedelta(seconds=1)).isoformat()
        Organization.objects.filter(pk=org.pk).update(generated_retention_activation=activation)
        page.reload()
        expect(page.locator('#retention-built')).to_contain_text('active')
        page.locator('#retention-built').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts/f'active-{label}.png'), full_page=False)
        # Unknown write outcomes are never automatically replayed.
        writes = []
        def lose(route):
            writes.append(route.request.method)
            route.abort('failed')
        page.route('**/settings/generated-retention/change', lose)
        page.locator('#retention-built-days').fill('3')
        page.locator('#generatedRetentionForm button').click()
        expect(page.locator('#generatedRetentionForm')).to_contain_text('unknown')
        expect(page.locator('#retention-built-days')).to_have_value('3')
        assert writes == ['POST']
        page.locator('#generatedRetentionForm [data-settings-dirty-status]').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts/f'error-{label}.png'), full_page=False)
        page.unroute('**/settings/generated-retention/change')
        # Status unavailable is displayed with quiet read recovery.
        page.route('**/settings/generated-retention/'+str(job.pk), lambda route: route.fulfill(status=503, body='unavailable'))
        page.evaluate("""url => { const form=document.getElementById('generatedRetentionForm');
            form.dispatchEvent(new CustomEvent('settings:success', {bubbles:true, detail:{status_url:url}})); }""", f'/orgs/{org.slug}/settings/generated-retention/{job.pk}')
        expect(page.locator('#generatedImpactStatus')).to_contain_text('unavailable', timeout=15000)
        page.locator('#generatedImpactStatus').scroll_into_view_if_needed()
        page.screenshot(path=str(artifacts/f'unavailable-{label}.png'), full_page=False)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not errors
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_generated_policy_chromium(live_server, login, org_admin, org, monkeypatch, tmp_path, settings):
    exercise(live_server, login, org_admin, org, monkeypatch, tmp_path, settings)


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_generated_policy_phone(live_server, login, org_admin, org, monkeypatch, tmp_path, settings):
    exercise(live_server, login, org_admin, org, monkeypatch, tmp_path, settings, mobile=True)
