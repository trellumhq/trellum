"""Report Options opens an owned workspace with an authorized attachment."""
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.assistant import context_refs
from apps.assistant.models import AssistantSession
from apps.core import roles


@pytest.fixture
def report_author(member, grant_studio, studio_tree, make_assistant_config):
    grant_studio(member, studio_tree, roles.DEVELOPER)
    make_assistant_config(studio_tree.org, actions_enabled=True, share_report_source=True)
    return member


@pytest.mark.django_db
def test_report_chat_permissions_and_attachment(login, report_author, viewer, selected_viewer,
        report_row, prefix):
    url = f'{prefix}/reports/{report_row.slug}/chat'
    for user in (viewer, selected_viewer):
        denied = login(user)
        assert denied.get(url).status_code in (403, 404)
        assert denied.post(url).status_code in (403, 404)
    author = login(report_author)
    assert author.get(url).json() == {'actor': str(report_author.pk)}
    assert not AssistantSession.objects.exists()
    assert author.post(f'{prefix}/reports/other-report/chat').status_code == 404

    headers = {'HTTP_IDEMPOTENCY_KEY': 'report-edit-operation', 'HTTP_X_TRELLUM_CHAT_ACTOR': str(report_author.pk)}
    response = author.post(url, **headers)
    assert response.status_code == 201
    replay = author.post(url, **headers)
    assert replay.status_code == 200 and replay.json() == response.json()
    chat = AssistantSession.objects.get()
    assert chat.purpose == 'workspace' and chat.user == report_author and chat.transcript == []
    attachment, = chat.to_full()['context_refs']
    refs = [{name: attachment[name] for name in ('kind', 'id', 'revision')}]
    resolved, = context_refs.resolve(refs, studio=report_row.studio, actor=report_author, session=chat)
    assert resolved['report'] == report_row.slug
    assert parse_qs(urlsplit(response.json()['chat_url']).query)['conversation'] == [str(chat.pk)]

    config = report_row.studio.org.assistant_config
    config.share_report_source = False
    config.save(update_fields=['share_report_source'])
    assert author.get(url).status_code == 403
    assert author.post(url, **headers).status_code == 403
    assert AssistantSession.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_repository_report_options_opens_chat(live_server, login, report_author, report_row, studio_tree,
        monkeypatch):
    from django.db import connection
    from playwright.sync_api import expect, sync_playwright
    from apps.assistant import llm

    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    monkeypatch.setattr(llm, 'is_available_cached', lambda org, purpose='chat': (True, ''))
    output = studio_tree.output_dir / report_row.slug
    output.mkdir(parents=True, exist_ok=True)
    (output / 'index.html').write_text(
        '<html><body><div class="fw-header"><div class="fw-header-right"></div></div></body></html>',
        encoding='utf-8')
    path = f'/s/{studio_tree.org.slug}/{studio_tree.slug}/r/{report_row.slug}/index.html'
    client = login(report_author)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': 1600, 'height': 900})
        page.context.add_cookies([{'name': k, 'value': v.value, 'url': live_server.url} for k, v in client.cookies.items()])
        page.goto(live_server.url + path)
        page.get_by_role('button', name='Options', exact=True).click()
        page.get_by_role('menuitem', name='Open in Chat', exact=True).click()
        page.wait_for_url('**/chat?conversation=*&repositoryEdit=1')
        expect(page.locator('#assistantContextChips [data-kind="report"]')).to_have_count(1)
        expect(page.get_by_text('Apply layout and source changes', exact=False)).to_be_visible()
        browser.close()
    assert AssistantSession.objects.get().transcript == []
