"""Creation network loss and capacity preserve drafts in the shared client."""
import pytest
from playwright.sync_api import expect
from apps.assistant.tests.test_widget_browser import browser, PAGE, PAGE_HTML, REPLY  # noqa: F401
from apps.assistant.views import _widget_bundle


@pytest.mark.parametrize('outcome', ['lost-response', 'capacity'])
def test_creation_outcomes(browser, outcome):
    keys, writes = [], []
    with browser.new_context(viewport={'width': 1440, 'height': 900}) as context:
        page = context.new_page()
        def respond(route):
            request = route.request
            path = request.url.removeprefix('http://reports.test')
            if path == '/api/assistant/widget.js':
                route.fulfill(body=_widget_bundle(), content_type='application/javascript')
            elif '/assistant/available' in path:
                route.fulfill(json={'available': True, 'suggestions': [], 'deadline_s': 30})
            elif request.method == 'POST' and path.endswith('/sessions'):
                keys.append(request.headers.get('idempotency-key'))
                if outcome == 'capacity':
                    route.fulfill(status=409, json={'code': 'chat_limit_reached', 'error': 'Stored chat limit reached.', 'count': 200, 'cap': 200, 'manage_url': '/orgs/demo/my-chats'})
                elif len(keys) == 1:
                    # The synthetic server committed row 7, then lost its reply.
                    route.abort('failed')
                else:
                    route.fulfill(json={'id': 7, 'scope': 'report', 'report': 'player-overview'})
            elif request.method == 'POST' and path.endswith('/message'):
                writes.append(request.post_data_json)
                route.fulfill(content_type='text/event-stream', body=REPLY)
            elif request.resource_type == 'document':
                route.fulfill(content_type='text/html', body=PAGE_HTML)
            else:
                route.fulfill(status=204)
        page.route('http://reports.test/**', respond)
        page.goto(PAGE)
        page.locator('#assistantAsk').click()
        page.locator('#assistantInput').fill('Preserve this unsent question')
        page.locator('#assistantSend').click()
        expect(page.locator('#assistantInput')).to_have_value('Preserve this unsent question')
        assert keys[0] and 16 <= len(keys[0]) <= 80
        assert writes == []
        if outcome == 'capacity':
            link = page.locator('#assistantSystemStatus').get_by_role('link', name='Manage my chats')
            expect(link).to_be_visible()
            expect(page.locator('#assistantMessages .assistant-error-banner')).to_have_count(0)
            expect(page.locator('.assistant-retry')).to_have_count(0)
            assert link.get_attribute('href') == '/orgs/demo/my-chats'
            assert link.get_attribute('target') == '_blank'
        else:
            expect(page.locator('.assistant-retry')).to_be_visible()
            page.locator('.assistant-retry').click()
            expect(page.locator('#assistantMessages')).to_contain_text('Hello from the fake model')
            assert keys == [keys[0], keys[0]]
            assert len(writes) == 1


def test_lost_creation_keys_follow_report_context(browser):
    keys, writes = [], []
    with browser.new_context(viewport={'width': 1440, 'height': 900}) as context:
        page = context.new_page()

        def respond(route):
            request = route.request
            path = request.url.removeprefix('http://reports.test')
            if path == '/api/assistant/widget.js':
                route.fulfill(body=_widget_bundle(), content_type='application/javascript')
            elif '/assistant/available' in path:
                route.fulfill(json={'available': True, 'suggestions': [], 'actor_id': '7'})
            elif request.method == 'POST' and path.endswith('/sessions'):
                keys.append((request.post_data_json['report'], request.headers['idempotency-key']))
                if len(keys) < 3:
                    route.abort('failed')
                else:
                    route.fulfill(json={'id': 7, 'scope': 'report', 'report': 'player-overview'})
            elif request.method == 'POST' and path.endswith('/message'):
                writes.append(request.post_data_json)
                route.fulfill(content_type='text/event-stream', body=REPLY)
            elif request.resource_type == 'document':
                route.fulfill(body=PAGE_HTML, content_type='text/html')
            else:
                route.fulfill(status=204)

        page.route('http://reports.test/**', respond)
        page.goto(PAGE)
        page.locator('#assistantAsk').click()
        for index, report in enumerate(['player-overview', 'revenue', 'player-overview']):
            page.evaluate("report => window.dispatchEvent(new CustomEvent('trellum:assistant-context', {detail:{report}}))", report)
            expect(page.locator('#assistantSend')).to_be_enabled()
            page.locator('#assistantInput').fill('Question for ' + report)
            page.locator('#assistantSend').click()
            if index < 2:
                expect(page.locator('.assistant-retry')).to_be_visible()
        expect(page.locator('#assistantMessages')).to_contain_text('Hello from the fake model')
        assert [report for report, _ in keys] == ['player-overview', 'revenue', 'player-overview']
        assert keys[0][1] == keys[2][1]
        assert keys[0][1] != keys[1][1]
        assert len(writes) == 1
