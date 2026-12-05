"""Native preview Chromium journey, with synthetic input and no review server."""
import pytest
from playwright.sync_api import expect, sync_playwright

from trellum.components import Section
from trellum.preview import export_preview, render_preview
from trellum.testing.test_native_preview import HOSTILE, ratio_context, synthetic_context


def _open(browser, width=1600, height=900):
    page = browser.new_page(viewport={'width': width, 'height': height})
    errors, requests = [], []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    page.on('request', lambda request: requests.append(request.url))
    page.route('**/*', lambda route: route.abort())
    page.set_content(render_preview(export_preview(synthetic_context())), wait_until='load')
    page.wait_for_function('window._fwPreviewReady === true')
    return page, errors, requests


def _values(page):
    return page.evaluate('Object.values(window._chartInstances)[0].data.datasets[0].data')


def test_native_ratio_bar_reaggregates_after_discount_slider_filter():
    from trellum.preview.worker import prepare

    html = prepare(export_preview(ratio_context()))['html']
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors, requests = [], []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.on('request', lambda request: requests.append(request.url))
        page.route('**/*', lambda route: route.abort())
        page.set_content(html, wait_until='load')
        page.wait_for_function('() => window._fwPreviewReady === true')
        assert _values(page) == [0.4, None]
        minimum = page.get_by_role('slider', name='Discount % minimum')
        minimum.press('End')
        page.wait_for_function('() => Object.values(window._chartInstances)[0]?.data.datasets[0].data[0] === 0.375')
        assert _values(page) == [0.375, None]
        page.locator('select.fw-dropdown').evaluate('el => el._fwSlimSelect.setSelected(["Direct"])')
        page.wait_for_function('() => !Object.values(window._chartInstances)[0]?.data.labels.length')
        assert requests == [] and errors == []
        browser.close()


def test_native_linked_filter_chart_table_and_hostile_text(tmp_path):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page, errors, requests = _open(browser)
        expect(page.locator('.fw-kpi-value')).to_have_text('100')
        assert _values(page) == [30, 70]
        expect(page.locator('.fw-data-table tbody tr')).to_have_count(4)
        assert page.locator('img,iframe,object,embed,script[src],link[href]').count() == 0
        expect(page.locator('a[href^="http"]')).to_have_count(1)
        expect(page.locator('.trellum-source a')).to_have_attribute('rel', 'noopener noreferrer')
        assert page.evaluate('window.pwned') is None
        assert HOSTILE in page.locator('.fw-data-table').inner_text()
        # Use the real searchable native dropdown's visible options and verify dark theme overrides vendor CSS.
        import os
        from pathlib import Path
        page.locator('.ss-main').click()
        content_bg = page.locator('.ss-content:visible').evaluate('n => getComputedStyle(n).backgroundColor')
        search_bg = page.locator('.ss-content:visible .ss-search input').evaluate('n => getComputedStyle(n).backgroundColor')
        assert content_bg != 'rgb(255, 255, 255)' and search_bg != 'rgb(255, 255, 255)'
        artifacts = Path(os.environ.get('TRELLUM_UI_ARTIFACTS', '/tmp/trellum-ui-artifacts'))
        artifacts.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(artifacts / 'native-preview-dropdown-dark.png'))
        page.locator('.ss-option').filter(has_text='A').filter(has_not_text='B').click()
        expect(page.locator('.fw-kpi-value')).to_have_text('40')
        assert _values(page) == [10, 30]
        expect(page.locator('.fw-data-table tbody tr')).to_have_count(2)
        page.keyboard.press('Escape')
        # Date range uses the native picker and the same filter engine.
        page.locator('.fw-date-trigger').click()
        page.locator('input[data-edge="max"]').fill('2026-01-01')
        page.locator('input[data-edge="max"]').dispatch_event('change')
        expect(page.locator('.fw-kpi-value')).to_have_text('10')
        assert _values(page) == [10]
        expect(page.locator('.fw-data-table tbody tr')).to_have_count(1)
        page.get_by_role('button', name='All', exact=True).click()
        page.keyboard.press('Escape')
        page.locator('select.fw-dropdown').evaluate('el => el._fwSlimSelect.setSelected([])')
        expect(page.locator('.fw-kpi-value')).to_have_text('100')
        # Sort and search operate on native delivered rows.
        page.locator('th').filter(has_text='value').click()
        expect(page.locator('tbody tr').first.locator('td').nth(2)).to_have_text('40')
        page.locator('th').filter(has_text='value').click()
        expect(page.locator('tbody tr').first.locator('td').nth(2)).to_have_text('10')
        page.locator('.fw-table-search').fill('alpha')
        expect(page.locator('tbody tr')).to_have_count(1)
        expect(page.locator('tbody tr td').nth(2)).to_have_text('30')
        page.locator('.fw-table-search').fill('')
        expect(page.locator('tbody tr')).to_have_count(4)
        # Ordinary chart pointer interaction produces a native tooltip.
        page.evaluate("""() => {
            const c = Object.values(window._chartInstances)[0];
            c.options.animation = false; c.update();
        }""")
        point = page.evaluate("""() => {
            const c=Object.values(window._chartInstances)[0], p=c.getDatasetMeta(0).data[0];
            const r=c.canvas.getBoundingClientRect(); return {x:r.x+p.x,y:r.y+p.y};
        }""")
        page.mouse.move(point['x'], point['y'])
        expect(page.locator('.fw-chart-tooltip')).to_be_visible()
        expect(page.locator('.fw-chart-tooltip')).to_contain_text('2026-01-01')
        page.mouse.move(0, 0)
        page.locator('.fw-table-search').blur()
        page.evaluate('scrollTo(0, 0)')
        page.screenshot(path=str(tmp_path / 'desktop-1600x900.png'), full_page=True)
        assert requests == [] and errors == []
        browser.close()


@pytest.mark.heavy
def test_native_preview_mobile_layout(tmp_path):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page, errors, requests = _open(browser, 390, 844)
        expect(page.locator('.fw-kpi-value')).to_have_text('100')
        boxes = page.locator('.fw-panel').evaluate_all('els => els.map(e=>{let r=e.getBoundingClientRect();return {x:r.x,y:r.y,width:r.width}})')
        assert boxes[1]['y'] > boxes[0]['y']
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=str(tmp_path / 'mobile-390x844.png'), full_page=True)
        assert requests == [] and errors == []
        browser.close()


def test_hostile_native_field_sinks_and_prototype_categories():
    ctx = synthetic_context()
    ctx.config['name'] = HOSTILE
    ctx.set_header(subtitle=HOSTILE)
    ctx.sections[1]['title'] = HOSTILE
    grid = ctx.sections[1]['components'][1]
    grid.children[0].title = HOSTILE
    chart = grid.children[0].children[0]
    chart.title = HOSTILE
    chart.header_context = HOSTILE
    column = 'note\" onfocus=\"window.pwned=1'
    chart.df.rename(columns={'note': column}, inplace=True)
    chart.x = column
    grid.children[1].children[0].columns = ['day', 'group', 'value', column]
    ctx.sections[1]['components'][0].kpis[0]['label'] = HOSTILE
    ctx.add_section('', [Section(HOSTILE, [], collapsible=True)])
    bar = ctx.sections[0]['components'][1]
    bar.filters = [{'column':column, 'label':HOSTILE},
                   {'column':'day', 'type':'date_range', 'label':HOSTILE}]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors, requests = [], []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.on('request', lambda request: requests.append(request.url))
        page.route('**/*', lambda route: route.abort())
        page.set_content(render_preview(export_preview(ctx)), wait_until='load')
        page.wait_for_function('window._fwPreviewReady')
        assert page.locator('h1').inner_text() == HOSTILE
        assert page.locator('h2').first.inner_text() == HOSTILE
        assert page.locator('h3').first.inner_text() == HOSTILE
        assert page.locator('.fw-chart-title').inner_text() == HOSTILE
        assert page.locator('.fw-filter-label').first.text_content() == HOSTILE
        assert page.locator('img,iframe,object,embed,script[src],style:not(head > style)').count() == 0
        page.locator('select.fw-dropdown').evaluate('el => el._fwSlimSelect.setSelected(["__proto__"])')
        expect(page.locator('.fw-kpi-value')).to_have_text('40')
        assert _values(page) == [40]
        assert page.evaluate('Object.values(window._chartInstances)[0].data.labels') == ['__proto__']
        assert page.evaluate('window.pwned') is None
        assert page.locator('[onfocus],[onerror]').count() == 0
        assert requests == [] and errors == []
        browser.close()


def test_native_preview_collapsible_section_toggles():
    from trellum.components import Panel

    ctx = synthetic_context()
    ctx.add_section(
        'Freshness, scope and quality notes',
        [Panel([], title='Data scope note')],
        collapsible=True,
        default_collapsed=True,
    )
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        errors, requests = [], []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.on('request', lambda request: requests.append(request.url))
        page.route('**/*', lambda route: route.abort())
        page.set_content(render_preview(export_preview(ctx)), wait_until='load')
        page.wait_for_function('window._fwPreviewReady === true')
        collapsible = page.locator('.fw-collapsible').last
        body = collapsible.locator('.fw-collapsible-body')
        toggle = collapsible.locator('.fw-collapsible-toggle')
        expect(collapsible).to_have_class('fw-section fw-collapsible fw-collapsed')
        expect(body).to_be_hidden()
        toggle.click()
        expect(collapsible).to_have_class('fw-section fw-collapsible')
        expect(body).to_be_visible()
        toggle.click()
        expect(collapsible).to_have_class('fw-section fw-collapsible fw-collapsed')
        expect(body).to_be_hidden()
        assert requests == [] and errors == []
        browser.close()


def test_native_preview_nested_identity_and_review_retarget_and_horizontal_range():
    from datetime import date

    import pandas as pd

    from trellum.components import BarChart, DataSource, Grid, KpiRow, Panel, RenderContext, Section
    from trellum.report import ReportContext
    from trellum.themes import DefaultTheme

    df = pd.DataFrame({
        'day': [date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)],
        'region': ['North', 'East', 'South'],
        'value': [10, 30, 20],
    })
    rctx = RenderContext(theme=DefaultTheme)
    grid = Grid([Panel([BarChart(df, 'region', 'value', title='Horizontal bars', horizontal=True)], title='Bar panel')], columns=1)
    rendered_grid = rctx.render_child(grid)
    assert 'id="fw_c1" data-fw-kind="BarChart"' in rendered_grid
    assert rendered_grid.count('data-fw-kind=') == 1

    # Collapsible Section from trellum/components/layout.py exposes button a11y + inert body.
    coll_html = rctx.render_child(
        Section('Notes', ['<a href="#inside">Inside</a>'], collapsible=True, default_collapsed=True)
    )
    assert 'role="button"' in coll_html
    assert 'tabindex="0"' in coll_html
    assert 'aria-expanded="false"' in coll_html
    assert ' inert>' in coll_html

    ctx = ReportContext({'name': 'Nested Review Smoke'}, 'nested-review', '/unused')
    ctx.add_section('', [DataSource('d', df)])
    ctx.add_section('Summary', [
        KpiRow([{'label': 'Total', 'column': 'value', 'agg': 'sum', 'format': 'number'}], dataset_id='d'),
        Grid([Panel([BarChart(df, 'region', 'value', title='Horizontal bars', dataset_id='d', horizontal=True)], title='Bar panel')], columns=1),
    ])
    raw_html = render_preview(export_preview(ctx))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 1280, 'height': 900})
        errors = []
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.route('**/*', lambda route: route.abort())
        page.set_content('<iframe id="previewHost" sandbox="allow-scripts" style="width:1200px;height:860px;border:0"></iframe>')
        page.locator('#previewHost').evaluate('(el, doc) => { el.srcdoc = doc; }', raw_html)
        frame = page.frame_locator('#previewHost')
        expect(frame.locator('.fw-kpi-card').first).to_be_visible()
        handle = page.locator('#previewHost').element_handle().content_frame()
        handle.wait_for_function('window._fwPreviewReady === true && !!document.getElementById("fwrvSelect")')
        page.evaluate("""() => {
            const ifr = document.getElementById('previewHost');
            window._testReviewMsgs = [];
            window._testReviewChannel = new MessageChannel();
            window._testReviewChannel.port1.onmessage = (e) => {
                window._testReviewMsgs.push(e.data);
                if (e.data && e.data.type === 'ready') {
                    window._testReviewChannel.port1.postMessage({type: 'select', value: true});
                }
            };
            window._testReviewChannel.port1.start();
            ifr.contentWindow.postMessage({type: 'fw-native-connect', version: 1}, '*', [window._testReviewChannel.port2]);
        }""")
        handle.wait_for_function('document.body.classList.contains("fwrv-selecting")')

        # Click lower target first so the popover below it leaves the upper KPI uncovered,
        # then click the upper KPI while #fwrvPop is open to verify retargeting.
        kpi = frame.locator('.fw-kpi-card').first
        chart_title = frame.locator('.fw-chart-title').first
        chart_title.click()
        expect(frame.locator('#fwrvPop')).to_be_visible()
        kpi.click()
        expect(frame.locator('#fwrvPop')).to_be_visible()
        frame.locator('#fwrvPopText').fill('Update KPI card')
        frame.locator('#fwrvPopQueue').click()
        page.wait_for_function("() => window._testReviewMsgs.some(m => m && m.type === 'queue_sync' && Array.isArray(m.value) && m.value.length === 1)")
        synced = page.evaluate("() => window._testReviewMsgs.filter(m => m && m.type === 'queue_sync').pop().value")
        assert synced[0]['kind'] == 'KPI'

        # Horizontal bar chart vertical drag selects category range.
        canvas = frame.locator('canvas').first
        box = canvas.bounding_box()
        page.mouse.move(box['x'] + box['width'] * 0.5, box['y'] + box['height'] * 0.25)
        page.mouse.down()
        page.mouse.move(box['x'] + box['width'] * 0.5, box['y'] + box['height'] * 0.75, steps=5)
        page.mouse.up()
        expect(frame.locator('#fwrvPopData')).to_be_visible()
        expect(frame.locator('#fwrvPopData')).to_contain_text('RANGE')
        assert errors == []
        browser.close()
