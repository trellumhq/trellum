"""One smoke test that runs the shipped widget bundle on a report page."""

import json

import pytest

PAGE = "http://reports.test/s/demo/casino/r/player-overview/index.html"
PAGE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Player Overview</title></head><body>
  <div class="fw-header-right"><div id="fwOptionsWrap"></div></div>
  <script src="/api/assistant/widget.js"></script>
</body></html>"""
REPLY = (
    'data: {"type": "turn_start"}\n\n'
    'data: {"type": "text_delta", "text": "Hello from the fake model"}\n\n'
    'data: {"type": "done"}\n\n'
)


@pytest.fixture(scope="module")
def browser():
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        pytest.skip("Playwright is not installed")

    with sync_playwright() as playwright:
        try:
            instance = playwright.chromium.launch(headless=True)
        except Error as exc:  # pragma: no cover - depends on local browsers
            pytest.skip(f"chromium is unavailable: {exc}")
        yield instance
        instance.close()


@pytest.mark.parametrize('surface', ['share', 'snapshot'])
def test_mounted_widget_and_context_are_hidden_by_chrome_policy(browser, surface):
    """Inspect actual DOM ancestry: nested controls inherit the panel's hiding."""
    from playwright.sync_api import expect
    from apps.assistant.views import _widget_bundle
    from apps.reports.snapshot import _CHROME_HIDE_CSS
    from apps.reports.views import _SHARE_HIDE_CHROME_CSS

    with browser.new_context(viewport={'width': 1440, 'height': 900}) as context:
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))

        def respond(route):
            if route.request.url.endswith('/widget.js'):
                route.fulfill(body=_widget_bundle(), content_type='application/javascript')
            elif '/assistant/available' in route.request.url:
                # Even an affirmative availability response cannot expose the
                # widget when share or snapshot chrome rules apply.
                route.fulfill(json={'available': True, 'suggestions': []})
            elif route.request.resource_type == 'document':
                route.fulfill(content_type='text/html', body=PAGE_HTML.replace(
                    '<body>', '<body data-console-workspace-url="/s/demo/casino/chat">'))
            else:
                route.fulfill(status=204)

        page.route('**/*', respond)
        page.goto(PAGE)
        page.locator('#assistantAsk').click()
        expect(page.locator('#assistantPanel')).to_be_visible()
        page.locator('#assistantContextPicker').evaluate('(node) => { node.hidden = false; }')
        expect(page.locator('#assistantContextSearch')).to_be_visible()
        expect(page.locator('#assistantEditWorkspace')).to_be_visible()
        page.add_style_tag(content=_SHARE_HIDE_CHROME_CSS if surface == 'share' else _CHROME_HIDE_CSS)
        mounted = page.locator('[id^="assistant"]')
        assert mounted.count() > 0
        assert mounted.evaluate_all('(nodes) => nodes.filter(node => node.getClientRects().length).map(node => node.id)') == []
        assert errors == []


@pytest.mark.parametrize('restore_failure', [None, 404, 503, 'network'])
def test_widget_boots_opens_and_posts_with_the_csrf_header(browser, restore_failure):
    from apps.assistant.views import _widget_bundle

    context = browser.new_context(viewport={"width": 1440, "height": 800})
    context.add_cookies([{"name": "csrftoken", "value": "tok123", "url": PAGE}])
    if restore_failure:
        context.add_init_script("localStorage.setItem('assistant_session_id_v2', JSON.stringify({'demo/casino/report_qa/player-overview': 99}));")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    posts = []

    def respond(route):
        request = route.request
        path = request.url.removeprefix("http://reports.test")
        if path == "/api/assistant/widget.js":
            route.fulfill(body=_widget_bundle(), content_type="application/javascript")
        elif path.startswith("/s/demo/casino/api/assistant/available"):
            route.fulfill(content_type="application/json", body=json.dumps(
                {"available": True, "suggestions": [], "deadline_s": 30, "studio_name": "Casino"}
            ))
        elif request.method == "POST" and path.endswith("/sessions"):
            posts.append((path, request.headers))
            route.fulfill(content_type="application/json", body=json.dumps(
                {"id": 7, "scope": "studio", "report": None}
            ))
        elif path.endswith('/sessions/99'):
            if restore_failure == 'network':
                route.abort('failed')
            else:
                route.fulfill(status=restore_failure, json={'error': 'Conversation unavailable'})
        elif request.method == "POST" and path.endswith("/sessions/7/message"):
            posts.append((path, request.headers))
            route.fulfill(content_type="text/event-stream", body=REPLY)
        elif request.resource_type == "document":
            route.fulfill(content_type="text/html", body=PAGE_HTML)
        else:
            route.fulfill(status=204)

    page.route("http://reports.test/**", respond)
    try:
        page.goto(PAGE, wait_until="load")
        ask = page.locator("#assistantAsk")
        ask.wait_for(state="visible")
        ask.click()
        page.locator("#assistantPanel.assistant-open").wait_for()
        page.locator("#assistantInput").fill("How was revenue?")
        page.locator("#assistantSend").click()
        page.locator("#assistantMessages").get_by_text("Hello from the fake model").wait_for()
        assert page.locator('.assistant-msg.user .assistant-speaker').inner_text() == 'You'
        assert page.locator('.assistant-msg.assistant .assistant-speaker').inner_text() == 'Trellum'
        assert [path for path, _ in posts] == [
            "/s/demo/casino/api/assistant/sessions",
            "/s/demo/casino/api/assistant/sessions/7/message",
        ]
        assert all(headers.get("x-csrftoken") == "tok123" for _, headers in posts)
        assert all(headers.get('x-trellum-chat-purpose') == 'report_qa' for _, headers in posts)
        assert page.evaluate('document.body.style.paddingRight') == ''
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [
    {'width': 1440, 'height': 900},
    pytest.param({'width': 390, 'height': 844}, marks=pytest.mark.heavy),
])
def test_history_preserves_kept_conversation_on_delete_refusal(browser, viewport):
    from pathlib import Path
    from playwright.sync_api import expect
    from apps.assistant.views import _widget_bundle

    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    def respond(route):
        path = route.request.url.removeprefix('http://reports.test').split('?', 1)[0]
        if path == '/api/assistant/widget.js':
            route.fulfill(body=_widget_bundle(), content_type='application/javascript')
        elif path.endswith('/available'):
            route.fulfill(json={'available': True, 'suggestions': [], 'studio_name': 'Casino'})
        elif path.endswith('/sessions'):
            route.fulfill(json={'sessions': [{'id': 7, 'scope': 'full', 'title': 'Kept analysis'}]})
        elif path.endswith('/sessions/7') and route.request.method == 'DELETE':
            route.fulfill(status=409, json={'code': 'kept_work', 'error': 'This conversation contains kept work. Discard its kept work before deleting the conversation.'})
        elif route.request.resource_type == 'document':
            route.fulfill(body=PAGE_HTML.replace('<head>', '<head><meta charset="utf-8">'), content_type='text/html; charset=utf-8')
        else:
            route.fulfill(status=204)
    page.route('**/*', respond)
    page.on('dialog', lambda dialog: dialog.accept())
    page.goto(PAGE)
    page.wait_for_function("document.getElementById('assistantAsk') && !document.getElementById('assistantAsk').classList.contains('assistant-hidden')")
    # The framework header button is hidden on phones; the shared shortcut
    # opens the same sheet without adding a synthetic mobile shell.
    page.keyboard.press('Control+/')
    page.locator('#assistantHistory').click()
    page.get_by_role('button', name='Delete conversation', exact=True).click()
    expect(page.locator('[data-delete-error]')).to_contain_text('Discard its kept work')
    expect(page.locator('.assistant-hrow')).to_have_count(1)
    expect(page.locator('.assistant-htitle')).to_have_text('Kept analysis')
    artifact = Path('/tmp/trellum-chat301-review')
    artifact.mkdir(exist_ok=True)
    page.screenshot(path=str(artifact / f'delete-guard-{viewport["width"]}.png'), full_page=True)
    page.keyboard.press('Escape')
    expect(page.locator('#assistantHistory')).to_be_focused()
    expect(page.locator('#assistantHistoryPop')).to_be_hidden()
    expect(page.locator('#assistantPanel')).to_be_visible()
    context.close()


def test_report_questions_are_separate_readonly_and_handoff_is_explicit(browser):
    from pathlib import Path
    import os
    from playwright.sync_api import expect
    from apps.assistant.views import _widget_bundle

    context = browser.new_context(viewport={'width': 1440, 'height': 900})
    context.add_init_script("localStorage.setItem('assistant_session_id_v2', JSON.stringify({'demo/casino/workspace':99,'demo/casino/report_qa/player-overview':7}))")
    page = context.new_page()
    requests, handoffs = [], []
    selector = {'kind': 'report', 'id': 'signed-' + 'x' * 300, 'revision': 'build-revision'}
    html = PAGE_HTML.replace('<title>', '<style>body{font:14px/1.6 Arial,sans-serif}</style><title>').replace('<body>', '<body><div data-console-actor="99" data-console-workspace-url="/s/demo/casino/chat"></div>')
    def respond(route):
        request = route.request
        path = request.url.removeprefix('http://reports.test').split('?', 1)[0]
        requests.append((request.method, path))
        if path == '/api/assistant/widget.js':
            route.fulfill(body=_widget_bundle(), content_type='application/javascript')
        elif path.endswith('/available'):
            route.fulfill(json={'available': True, 'suggestions': []})
        elif path.endswith('/sessions/7'):
            route.fulfill(json={'id': 7, 'purpose': 'report_qa', 'scope': 'report', 'report': 'player-overview',
                'transcript': [{'role': 'assistant', 'content': 'Read-only report answer'}, {'role': 'tool', 'proposal': {'id': 1, 'title': 'Authoring must not appear'}}]})
        elif path.endswith('/context'):
            assert request.headers['x-trellum-chat-purpose'] == 'report_qa'
            route.fulfill(json={'results': [{**selector, 'label': 'Player Overview', 'report': 'player-overview'}]})
        elif path.endswith('/handoff'):
            handoffs.append(request.post_data_json)
            assert request.headers['x-trellum-chat-purpose'] == 'report_qa'
            route.fulfill(status=201, json={'id': 42, 'purpose': 'workspace'})
        elif request.resource_type == 'document':
            route.fulfill(body=html, content_type='text/html')
        else:
            route.fulfill(status=204)
    page.route('**/*', respond)
    try:
        page.goto(PAGE)
        page.locator('#assistantAsk').click()
        expect(page.locator('#assistantMessages')).to_contain_text('Read-only report answer')
        expect(page.locator('.assistant-proposal')).to_have_count(0)
        assert not any(path.endswith('/sessions/99') for _, path in requests)
        assert page.evaluate('document.body.style.paddingRight') == ''
        panel = page.locator('#assistantPanel').bounding_box()
        for button in page.locator('.assistant-header button:visible').all():
            box = button.bounding_box()
            assert box['x'] >= panel['x'] and box['x'] + box['width'] <= panel['x'] + panel['width']
        artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-conversation-tree-review'))
        artifacts.mkdir(parents=True, exist_ok=True)
        page.locator('#assistantPanel').evaluate('async node => { await Promise.all(node.getAnimations().map(animation => animation.finished)); }')
        page.screenshot(path=str(artifacts / 'report-questions-desktop.png'))
        assert handoffs == []
        page.locator('#assistantEditWorkspace').click()
        page.wait_for_url('**/chat?conversation=42')
        assert handoffs == [{'report_ref': selector}]
    finally:
        context.close()


@pytest.mark.parametrize('admin', [False, True])
@pytest.mark.parametrize('report', [False, True])
def test_unavailable_widget_keeps_one_launcher_and_editable_draft(browser, admin, report):
    from playwright.sync_api import expect
    from apps.assistant.views import _widget_bundle

    state = {'available': False, 'reason': 'AI is not configured. An organization admin must set up AI.',
             'configured': False, 'can_configure': admin,
             'settings_url': '/orgs/demo/settings/assistant' if admin else None}
    posts = []
    with browser.new_context(viewport={'width': 1440, 'height': 900}) as context:
        page = context.new_page()
        def respond(route):
            request = route.request
            if request.method == 'POST':
                posts.append(request.url)
                route.fulfill(status=500)
            elif '/available' in request.url:
                route.fulfill(json=state)
            elif request.url.endswith('/api/assistant/widget.js'):
                route.fulfill(body=_widget_bundle(), content_type='application/javascript')
            elif request.resource_type == 'document':
                route.fulfill(body=PAGE_HTML, content_type='text/html')
            else:
                route.fulfill(status=204)
        page.route('**/*', respond)
        page.goto(PAGE if report else 'http://reports.test/s/demo/casino/')
        page.locator('#assistantAsk').click()
        expect(page.locator('#assistantAvailability')).to_contain_text('not configured')
        expect(page.locator('#assistantAvailability a')).to_have_count(1 if admin else 0)
        expect(page.locator('.assistant-unavailable')).to_have_count(0)
        page.locator('#assistantInput').fill('Unsent widget question')
        expect(page.locator('#assistantSend')).to_be_disabled()
        state.update(available=True)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.locator('#assistantSend')).to_be_enabled()
        expect(page.locator('#assistantInput')).to_have_value('Unsent widget question')
        assert not posts


@pytest.mark.parametrize('target', ['suggestion', 'setup'])
def test_availability_refresh_preserves_focused_controls(browser, target):
    from playwright.sync_api import expect
    from apps.assistant.views import _widget_bundle

    state = {
        'available': target == 'suggestion', 'studio_name': 'Initial',
        'suggestions': ['Compare regions', 'Explain the report'],
        'reason': 'AI is not configured.', 'configured': False,
        'can_configure': True, 'settings_url': '/orgs/demo/settings/assistant',
    }
    posts, errors = [], []
    with browser.new_context(viewport={'width': 1440, 'height': 900}) as context:
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))

        def respond(route):
            request = route.request
            if request.method == 'POST':
                posts.append(request.url)
                route.fulfill(status=500)
            elif '/available' in request.url:
                route.fulfill(json=state)
            elif request.url.endswith('/api/assistant/widget.js'):
                route.fulfill(body=_widget_bundle(), content_type='application/javascript')
            elif request.resource_type == 'document':
                route.fulfill(body=PAGE_HTML, content_type='text/html')
            else:
                route.fulfill(status=204)

        page.route('**/*', respond)
        page.goto(PAGE)
        page.locator('#assistantAsk').click()
        page.locator('#assistantInput').fill('Preserve my draft')
        control = (page.get_by_role('button', name='Compare regions', exact=True)
                   if target == 'suggestion' else page.locator('.assistant-setup'))
        control.focus()
        control.evaluate("node => { node.dataset.focusWitness = 'original'; }")

        def refresh(label):
            state['studio_name'] = label
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(page.locator('.assistant-title')).to_contain_text(label)

        refresh('Unchanged controls')
        expect(control).to_be_focused()
        expect(control).to_have_attribute('data-focus-witness', 'original')
        if target == 'suggestion':
            state['suggestions'] = ['A different question', 'Compare regions']
        else:
            state.update(reason='AI is disabled for this organization.', configured=True)
        refresh('Updated controls')
        expect(control).to_be_focused()
        if target == 'suggestion':
            state['suggestions'] = ['Latest available question']
        else:
            state['available'] = True
        refresh('Removed control')
        expect(page.locator('#assistantInput')).to_be_focused()
        expect(page.locator('#assistantInput')).to_have_value('Preserve my draft')
        assert posts == [] and errors == []


@pytest.mark.parametrize('viewport', [
    {'width': 1440, 'height': 900},
    pytest.param({'width': 375, 'height': 667}, marks=pytest.mark.heavy),
])
def test_context_search_stays_put_as_results_load(browser, viewport):
    from playwright.sync_api import expect
    from apps.assistant.views import _widget_bundle

    with browser.new_context(viewport=viewport) as context:
        page = context.new_page()
        pending = []

        def respond(route):
            path = route.request.url.split('?')[0]
            if path.endswith('/widget.js'):
                route.fulfill(body=_widget_bundle(), content_type='application/javascript')
            elif path.endswith('/available'):
                route.fulfill(json={'available': True, 'suggestions': [], 'studio_name': 'Casino'})
            elif path.endswith('/sessions') and route.request.method == 'POST':
                route.fulfill(json={'id': 7, 'scope': 'studio', 'report': None})
            elif path.endswith('/context'):
                pending.append(route)
            elif route.request.resource_type == 'document':
                route.fulfill(body=PAGE_HTML, content_type='text/html')
            else:
                route.fulfill(status=204)

        page.route('**/*', respond)
        page.goto(PAGE)
        page.wait_for_selector('#assistantAsk:not(.assistant-hidden)', state='attached')
        page.keyboard.press('Control+/')
        trigger = page.locator('#assistantAddContext')
        trigger.focus()
        page.locator('#assistantPanel').evaluate('el => Promise.all(el.getAnimations().map(a => a.finished))')
        initial = trigger.bounding_box()
        with page.expect_request('**/context?*'):
            trigger.click()
        search = page.locator('#assistantContextSearch')
        expect(search).to_be_focused()
        loading = search.bounding_box()
        pending.pop().fulfill(json={'results': [
            {'kind': 'report', 'id': f'example-{i}', 'revision': 'rev1', 'label': f'Report {i}'}
            for i in range(20)
        ]})
        first = page.locator('.assistant-context-choice').first
        expect(first).to_be_visible()
        assert page.locator('.assistant-context-choices').bounding_box()['height'] >= first.bounding_box()['height']
        assert search.bounding_box() == loading
        assert trigger.bounding_box() == initial
        page.keyboard.press('Escape')
        expect(trigger).to_be_focused()
