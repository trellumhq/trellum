"""The document scrolls native reports without granting access to the host."""
import os
import time
from pathlib import Path

import pandas as pd
import pytest
from playwright.sync_api import expect

from apps.assistant.tests.test_workspace_browser import author_workspace_browser, workspace_browser, ensure_work_overview  # noqa: F401
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate, fast_renderer, installed_package, trusted_install  # noqa: F401
from apps.assistant.tests.test_private_preview_browser import open_prepared
from apps.assistant import private_preview as previews
from trellum.components import DataSource, DataTable, FilterBar, KpiRow, LineChart, Section
from trellum.preview import export_preview
from trellum.report import ReportContext
from trellum.testing.test_native_preview import synthetic_context


def wait_for(page, expression, arg=None):
    # CDP evaluation avoids Playwright's string-eval polling under strict CSP.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if page.evaluate(expression, arg):
            return
        page.wait_for_timeout(25)
    assert page.evaluate(expression, arg), expression


@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_report_opening_keeps_chat_until_the_frame_is_sized(author_workspace_browser, fast_renderer, settings):
    page, base, chat, turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    context = {'studio': chat.studio, 'actor': chat.user, 'session': chat}
    item = synthetic_candidate(context)
    job = previews.admit(item[2], idempotency_key='steady-opening', **context)
    assert previews.run_once()
    payload = previews.deliver(job.pk, **context)
    page.goto(base + f'/chat?conversation={chat.pk}')
    expect(page.locator('#assistantMessages')).to_contain_text('Earlier private answer')
    page.locator('#assistantInput').fill('Keep my draft while opening')
    held = []
    page.route('**/previews/*/content', lambda route: held.append(route))
    with page.expect_request(lambda r: r.url.endswith('/content')):
        page.locator('#privateWorkList .assistant-work-open').click()
    # The pending destination must not replace Chat with an empty, short panel.
    expect(page.locator('[data-assistant-mount]')).to_be_visible()
    expect(page.locator('#privateReportPane')).to_be_hidden()
    expect(page.locator('[data-console-loading]')).to_be_visible()
    page.locator('#privateChatView').click()
    held.pop().fulfill(json=payload)
    expect(page.locator('[data-console-loading]')).to_have_count(0)
    expect(page.locator('#privateReportFrame iframe')).to_have_count(0)
    with page.expect_request(lambda r: r.url.endswith('/content')):
        page.locator('#privateWorkList .assistant-work-open').click()
    page.evaluate("""() => {
      window.openingFrames = [];
      const start = performance.now();
      function sample() {
        const pane = document.getElementById('privateReportPane');
        const frame = document.querySelector('#privateReportFrame iframe');
        const visible = !pane.hidden && getComputedStyle(pane).visibility === 'visible';
        if (visible) window.openingFrames.push({
          fit: document.getElementById('privateReportFrame').dataset.nativeFit,
          height: frame && frame.getBoundingClientRect().height,
          visibility: frame && getComputedStyle(frame).visibility
        });
        if (performance.now() - start < 2500) requestAnimationFrame(sample);
      }
      requestAnimationFrame(sample);
    }""")
    held.pop().fulfill(json=payload)
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible()
    wait_for(page, 'window.openingFrames.length > 2')
    assert page.evaluate("openingFrames.every(x => x.fit === 'true' && x.height > 0 && x.visibility === 'visible')")
    expect(page.locator('[data-console-loading]')).to_have_count(0)
    expect(page.locator('#assistantInput')).to_have_value('Keep my draft while opening')
    assert errors == [] and turns == []


@pytest.mark.parametrize('phone', [False, pytest.param(True, marks=pytest.mark.heavy)])
@pytest.mark.django_db(transaction=True)
def test_page_scroll_resize_overlay_and_restore(author_workspace_browser, fast_renderer, settings, phone):
    page, base, chat, turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    page.set_viewport_size({'width': 390 if phone else 1600, 'height': 844 if phone else 900})
    report = synthetic_context()
    data = report.sections[1]['components'][1].children[0].children[0].df
    report.add_section('More detail', [Section('Additional observations', [
        LineChart(data, 'day', 'value', title='Additional trend'),
        LineChart(data, 'day', 'value', title='Further trend'),
    ])])
    item = synthetic_candidate({'studio': chat.studio, 'actor': chat.user, 'session': chat}, value=export_preview(report))
    page.goto(base + f'/chat?conversation={chat.pk}')
    open_prepared(page, item)
    iframe = page.locator('#privateReportFrame iframe')
    expect(page.locator('#privateReportFrame')).to_have_attribute('data-native-fit', 'true')
    native = iframe.element_handle().content_frame()
    wait_for(page, 'document.scrollingElement.scrollHeight > innerHeight + 200')
    assert native.evaluate('document.scrollingElement.scrollHeight <= innerHeight + 1')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert iframe.get_attribute('sandbox') == 'allow-scripts'
    assert native.evaluate("() => { try { return parent.document.body.tagName; } catch (e) { return e.name; } }") == 'SecurityError'
    assert native.evaluate("() => { const s=document.createElement('script');s.textContent='window.injected=true';document.body.append(s);return !window.injected; }")
    # A window message is not the private frame's transferred sizing channel.
    before = iframe.evaluate('(node) => node.clientHeight')
    page.evaluate("window.postMessage({type:'height',value:1000000}, '*')")
    assert iframe.evaluate('(node) => node.clientHeight') == before
    page.mouse.move(200 if phone else 900, 400)
    page.mouse.wheel(0, 450)
    wait_for(page, 'scrollY > 100')
    assert native.evaluate('scrollY') == 0
    assert page.locator('#privateReportChat').bounding_box()['y'] >= 55
    page.locator('#privateReportChat').click()
    page.locator('#assistantInput').fill('Keep my draft while scrolling')
    box = page.locator('[data-assistant-mount]').bounding_box()
    assert box['y'] >= 56 and box['y'] + box['height'] <= page.viewport_size['height'] + 1
    artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-native-scroll'))
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / ('report-scroll-phone.png' if phone else 'report-scroll-desktop.png')))
    page.locator('#privateOverlayClose').click()
    # Filtering changes the table and document height in both directions.
    search = native.locator('.fw-table-search')
    search.fill('alpha')
    expect(native.locator('.fw-data-table tbody tr')).to_have_count(1)
    wait_for(page, '(before) => document.querySelector("#privateReportFrame iframe").clientHeight < before - 20', before)
    assert native.evaluate('document.scrollingElement.scrollHeight <= innerHeight + 1')
    search.fill('')
    expect(native.locator('.fw-data-table tbody tr')).to_have_count(4)
    wait_for(page, '(before) => document.querySelector("#privateReportFrame iframe").clientHeight >= before - 1', before)
    page.evaluate('scrollTo(0, 250)')
    wait_for(page, "Object.keys(sessionStorage).some(k => k.startsWith('trellum-report-view:') && JSON.parse(sessionStorage[k]).pageScroll >= 200)")
    ensure_work_overview(page)
    page.locator('#privateChatView').click()
    expect(iframe).to_have_count(0)
    expect(page.locator('#assistantInput')).to_have_value('Keep my draft while scrolling')
    ensure_work_overview(page)
    page.locator('#privateWorkList .assistant-work-open').click()
    expect(page.locator('#privateReportFrame')).to_have_attribute('data-native-fit', 'true')
    wait_for(page, 'scrollY >= 200')
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_have_text('100')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_private_report_switching_restores_toggle_filters(author_workspace_browser, fast_renderer, settings):
    page, base, chat, turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    context = {'studio': chat.studio, 'actor': chat.user, 'session': chat}
    data = pd.DataFrame({'device': ['Mobile', 'Desktop'], 'value': [25, 75]})

    def ready_report(title):
        report = ReportContext({'name': title}, 'device-report', '/unused')
        report.add_section('Results', [
            DataSource('devices', data),
            FilterBar('devices', data, [{'column': 'device', 'type': 'toggle', 'label': 'Device'}]),
            KpiRow([{'label': 'Total', 'column': 'value', 'agg': 'sum', 'format': 'number'}], dataset_id='devices'),
            DataTable(data, 'Devices', dataset_id='devices', searchable=True),
        ])
        item, _, candidate = synthetic_candidate(context, value=export_preview(report))
        previews.admit(candidate, idempotency_key=title.lower().replace(' ', '-'), **context)
        assert previews.run_once()
        return item.pk

    original = ready_report('Original report')
    copy = ready_report('Copied report')
    page.goto(base + f'/chat?conversation={chat.pk}')
    native = page.frame_locator('#privateReportPane:not(.is-opening) #privateReportFrame iframe:only-of-type')

    def switch_to(work_id, title):
        page.locator(f'#privateWorkList button.assistant-work-open[data-work="{work_id}"]').click()
        expect(page.locator('#privateReportFrame iframe:only-of-type')).to_have_attribute(
            'title', f'{title} · private native report',
        )

    def device(name):
        return native.locator('.fw-toggle-group[data-filter-id]').get_by_role('button', name=name, exact=True)

    def check(name, total):
        expect(device(name)).to_have_attribute('aria-pressed', 'true')
        expect(native.locator('.fw-kpi-value')).to_have_text(total)

    switch_to(original, 'Original report')
    check('All', '100')
    device('Mobile').click()
    check('Mobile', '25')
    native.locator('.fw-table-search').fill('Mobile')

    switch_to(copy, 'Copied report')
    check('All', '100')
    device('Desktop').click()
    check('Desktop', '75')

    switch_to(original, 'Original report')
    check('Mobile', '25')
    expect(native.locator('.fw-table-search')).to_have_value('Mobile')

    switch_to(copy, 'Copied report')
    check('Desktop', '75')
    expect(native.locator('.fw-table-search')).to_have_value('')
    assert turns == [] and errors == []


@pytest.mark.django_db(transaction=True)
def test_report_opens_with_isolated_sandboxed_oopif_throttling(
    live_server, viewer, org, studio_tree, login, assistant_config, fast_renderer, settings, monkeypatch,
):
    from django.db import connection
    from playwright.sync_api import sync_playwright
    from apps.assistant.models import AssistantSession

    monkeypatch.setenv('DJANGO_ALLOW_ASYNC_UNSAFE', 'true')
    monkeypatch.setitem(connection.settings_dict, 'CONN_MAX_AGE', 0)
    settings.CSP_REPORT_ONLY = False
    from apps.studios.models import StudioMembership
    StudioMembership.objects.filter(user=viewer, studio=studio_tree).update(role='developer')
    chat = AssistantSession.objects.create(
        user=viewer, org=org, studio=studio_tree, purpose='workspace', title='OOPIF test',
        state={'transcript': [{'role': 'assistant', 'content': 'Ready.'}]},
    )
    context = {'studio': studio_tree, 'actor': viewer, 'session': chat}
    item = synthetic_candidate(context)
    job = previews.admit(item[2], idempotency_key='oopif-opening', **context)
    assert previews.run_once()
    client = login(viewer)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            ignore_default_args=[
                '--disable-background-timer-throttling',
                '--disable-backgrounding-occluded-windows',
                '--disable-renderer-backgrounding',
                '--disable-features',
            ],
            args=[
                '--headless=new',
                '--site-per-process',
                '--enable-features=IsolateSandboxedIframes,ThrottleDisplayNoneAndVisibilityHiddenCrossOriginIframes',
            ],
        )
        try:
            ctx = browser.new_context(viewport={'width': 1440, 'height': 900})
            ctx.add_cookies([{'name': name, 'value': cookie.value, 'url': live_server.url}
                             for name, cookie in client.cookies.items()])
            page = ctx.new_page()
            errors = []
            page.on('pageerror', lambda err: errors.append(str(err)))
            base = f'{live_server.url}/s/{org.slug}/{studio_tree.slug}'
            page.goto(base + f'/chat?conversation={chat.pk}&work={item[0].pk}')
            expect(page.locator('#privateReportFrame')).to_have_attribute('data-native-fit', 'true', timeout=10000)
            expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible(timeout=10000)
            assert errors == []
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_framework_review_select_popover_pins_chart_point_and_send(author_workspace_browser, fast_renderer, settings):
    page, base, chat, turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    item = synthetic_candidate({'studio': chat.studio, 'actor': chat.user, 'session': chat})
    page.goto(base + f'/chat?conversation={chat.pk}')
    open_prepared(page, item)
    expect(page.locator('#privateReportFrame')).to_have_attribute('data-native-fit', 'true')
    expect(page.locator('#privateReviewBar')).to_be_visible()

    native = page.locator('#privateReportFrame iframe').element_handle().content_frame()
    expect(native.locator('.fw-kpi-card').first).to_be_visible()

    # Enter framework Select mode from the floating bottom-right review bar.
    page.locator('#privateReportSelect').click()
    expect(page.locator('#privateReportSelect')).to_have_attribute('aria-pressed', 'true')

    # Clicking a KPI opens the framework's inline popover inside the report frame.
    native.locator('.fw-kpi-card').first.click()
    expect(native.locator('#fwrvPop')).to_be_visible()
    native.locator('#fwrvPopText').fill('Check KPI formula')
    native.locator('#fwrvPopQueue').click()

    # Queue keeps Select mode active, drops numbered pin #1, and reveals Send 1.
    expect(page.locator('#privateReportSelect')).to_have_attribute('aria-pressed', 'true')
    expect(native.locator('.fwrv-pin')).to_have_count(1)
    expect(native.locator('.fwrv-pin').first).to_have_text('1')
    expect(page.locator('#privateQueueCount')).to_have_text('1')
    expect(page.locator('#privateReportSend')).to_be_visible()
    expect(page.locator('#privateReportSend')).to_have_text('Send 1')

    page.locator('#privateReportQueue').click()
    queued = page.locator('#privateQueueList textarea')
    queued.fill('')
    page.locator('#privateQueueClose').click()
    page.locator('#privateReportSend').click()
    expect(queued).to_be_focused()
    expect(page.locator('#privateReportStatus')).to_contain_text('Enter a non-empty request')
    assert turns == []
    queued.fill('Check KPI formula')
    page.locator('#privateQueueClose').click()

    # Clicking a plotted Chart.js point populates the POINT data chip and queues & sends both items.
    point = native.evaluate("""() => {
      const canvas = document.querySelector('canvas');
      const chart = window.Chart && Chart.getChart(canvas);
      const rect = canvas.getBoundingClientRect();
      const el = chart && chart.getDatasetMeta(0) && chart.getDatasetMeta(0).data[0];
      return el ? { x: rect.left + el.x, y: rect.top + el.y } : { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
    }""")
    frame_box = page.locator('#privateReportFrame iframe').bounding_box()
    page.mouse.click(frame_box['x'] + point['x'], frame_box['y'] + point['y'])
    expect(native.locator('#fwrvPop')).to_be_visible()
    expect(native.locator('#fwrvPopData')).to_be_visible()
    expect(native.locator('#fwrvPopData')).to_contain_text('POINT')
    expect(native.locator('#fwrvPopCapture')).to_be_visible()
    pop_geom = native.evaluate("""() => {
      const pop = document.getElementById('fwrvPop').getBoundingClientRect();
      const buttons = Array.from(document.querySelectorAll('#fwrvPop .fwrv-row button')).filter((el) => {
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden' && el.getClientRects().length > 0;
      });
      return {
        pop: { left: pop.left, right: pop.right, top: pop.top, bottom: pop.bottom, width: pop.width },
        buttons: buttons.map((el) => {
          const r = el.getBoundingClientRect();
          return { id: el.id, left: r.left, right: r.right, top: r.top, bottom: r.bottom };
        }),
      };
    }""")
    pop_box = pop_geom['pop']
    buttons = pop_geom['buttons']
    assert [b['id'] for b in buttons] == ['fwrvPopCancel', 'fwrvPopQueue', 'fwrvPopQueueSend', 'fwrvPopCapture']
    for btn in buttons:
      assert btn['left'] >= pop_box['left'] - 0.5, (btn, pop_box)
      assert btn['right'] <= pop_box['right'] + 0.5, (btn, pop_box)
      assert btn['top'] >= pop_box['top'] - 0.5, (btn, pop_box)
      assert btn['bottom'] <= pop_box['bottom'] + 0.5, (btn, pop_box)
    for idx, first in enumerate(buttons):
      for second in buttons[idx + 1:]:
        assert (
          first['right'] <= second['left'] + 0.5
          or second['right'] <= first['left'] + 0.5
          or first['bottom'] <= second['top'] + 0.5
          or second['bottom'] <= first['top'] + 0.5
        ), (first, second)
    assert buttons[3]['top'] >= max(b['bottom'] for b in buttons[:3]) - 0.5, buttons
    native.locator('#fwrvPopText').fill('Investigate this day')
    native.locator('#fwrvPopQueueSend').click()

    # Authoring overlay opens and sends both queued items, including the structured [POINT: ...] tag.
    expect(page.locator('[data-assistant-mount]')).to_be_visible()
    expect(page.locator('#assistantMessages')).to_contain_text('Synthetic answer from the model boundary.')
    expect(page.locator('#privateQueueCount')).to_have_text('0')
    expect(page.locator('#privateReportSend')).to_be_hidden()
    expect(native.locator('.fwrv-pin')).to_have_count(0)
    assert len(turns) == 1
    assert 'Check KPI formula' in turns[0]
    assert 'Investigate this day' in turns[0]
    assert '[POINT:' in turns[0]
    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_prepare_report_starts_at_top_instead_of_scrolling_to_bottom(author_workspace_browser, fast_renderer, settings):
    page, base, chat, turns, errors = author_workspace_browser
    settings.CSP_REPORT_ONLY = False
    page.set_viewport_size({'width': 1600, 'height': 900})
    report = synthetic_context()
    data = report.sections[1]['components'][1].children[0].children[0].df
    report.add_section('More detail', [Section('Additional observations', [
        LineChart(data, 'day', 'value', title='Additional trend'),
        LineChart(data, 'day', 'value', title='Further trend'),
    ])])
    item = synthetic_candidate({'studio': chat.studio, 'actor': chat.user, 'session': chat}, value=export_preview(report))
    page.goto(base + f'/chat?conversation={chat.pk}')
    open_prepared(page, item)
    expect(page.locator('#privateReportFrame')).to_have_attribute('data-native-fit', 'true')
    wait_for(page, 'document.scrollingElement.scrollHeight > innerHeight + 200')
    assert page.evaluate('scrollY') == 0

    page.evaluate('window.scrollTo(0, document.scrollingElement.scrollHeight)')
    wait_for(page, 'scrollY > 200')
    wait_for(page, "Object.keys(sessionStorage).some(k => k.startsWith('trellum-report-view:') && JSON.parse(sessionStorage[k]).pageScroll >= 200)")

    ensure_work_overview(page)
    page.locator('#privateChatView').click()
    expect(page.locator('#privateReportFrame iframe')).to_have_count(0)

    stale_content = [True]

    def handle_content(route):
        if stale_content[0]:
            stale_content[0] = False
            route.fulfill(
                status=409,
                content_type='application/json',
                body='{"error": "The installed renderer changed. Prepare this report again."}',
            )
        else:
            route.continue_()

    page.route('**/previews/*/content', handle_content)
    ensure_work_overview(page)
    page.locator('#privateWorkList .assistant-work-open').click()
    expect(page.locator('#privateReportPrepare')).to_be_visible()
    page.unroute('**/previews/*/content', handle_content)

    page.locator('#privateReportPrepare').click()
    expect(page.locator('#privateReportCancel')).to_be_visible()
    assert previews.run_once()
    expect(page.locator('#privateReportFrame')).to_have_attribute('data-native-fit', 'true')
    expect(page.frame_locator('#privateReportFrame iframe').locator('.fw-kpi-value')).to_be_visible()
    page.wait_for_timeout(150)
    assert page.evaluate('scrollY') == 0
    assert page.evaluate(
        "Object.keys(sessionStorage).some(k => k.startsWith('trellum-report-view:') && JSON.parse(sessionStorage[k]).pageScroll === 0)"
    )
    assert turns == [] and errors == []
