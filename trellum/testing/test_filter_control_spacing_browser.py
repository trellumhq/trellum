"""Geometry and immediate filtering through both real report renderers."""

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from trellum.preview import export_preview, render_preview
from trellum.rendering.cdn import copy_vendor_tree
from trellum.rendering.html_builder import render_report
from trellum.testing.test_native_preview import synthetic_context


def _context():
    ctx = synthetic_context()
    bar = ctx.sections[0]['components'][1]
    bar.filters = [
        {'column': 'group', 'label': 'Distribution platform and release territory'},
        {'column': 'note', 'label': 'Selected acquisition campaign with a longer descriptive name'},
        {'column': 'flag', 'label': 'Available reporting population', 'multi': False},
        {'column': 'day', 'type': 'date_range', 'label': 'Reporting date range'},
    ]
    # Long text is data, rendered by the actual dropdown rather than mock HTML.
    frame = ctx.sections[0]['components'][0].df
    frame['flag'] = frame['flag'].map({True: 'Included', False: 'Other'})
    frame.loc[frame['group'] == 'A', 'group'] = 'A long distribution platform name'
    return ctx


def _geometry(page):
    return page.evaluate('''() => {
        const box = e => {const r=e.getBoundingClientRect();
            return {x:r.x,y:r.y,right:r.right,bottom:r.bottom,width:r.width,height:r.height}};
        return {
            overflow: document.documentElement.scrollWidth-innerWidth,
            actions: [...document.querySelectorAll('.fw-filter-action')].map(e => ({
                ...box(e), lineHeight:parseFloat(getComputedStyle(e).lineHeight)})),
            items: [...document.querySelectorAll('.fw-filter-item')].map(e => ({
                ...box(e), label:box(e.querySelector('.fw-filter-label')),
                control:box(e.querySelector('.ss-main,.fw-date-trigger'))})),
            bar:box(document.querySelector('.fw-filter-bar')),
            kpi:box(document.querySelector('.fw-kpi-value')),
        };
    }''')


@pytest.mark.parametrize('renderer', ['standalone', 'native'])
@pytest.mark.parametrize('width,height', [(1600, 900), pytest.param(390, 844, marks=pytest.mark.heavy)])
def test_filter_control_spacing_and_behavior(tmp_path, renderer, width, height):
    ctx = _context()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': width, 'height': height})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        if renderer == 'native':
            page.route('**/*', lambda route: route.abort())
            page.set_content(render_preview(export_preview(ctx)), wait_until='load')
            page.wait_for_function('window._fwPreviewReady === true')
        else:
            render_report(ctx, str(tmp_path), auto_refresh=False)
            copy_vendor_tree(tmp_path)

            def serve(route):
                assert urlsplit(route.request.url).hostname == 'spacing.test'
                path = tmp_path / unquote(urlsplit(route.request.url).path).lstrip('/')
                if path.is_file():
                    route.fulfill(path=str(path), content_type=mimetypes.guess_type(path)[0] or 'application/octet-stream')
                else:
                    route.fulfill(status=404, body='Missing test asset')

            page.route('**/*', serve)
            page.goto('http://spacing.test/index.html', wait_until='networkidle')
        expect(page.locator('.fw-kpi-value')).to_have_text('100')
        page.evaluate('document.fonts.ready')
        metrics = _geometry(page)
        artifacts = os.environ.get('TRELLUM_UI_ARTIFACTS')
        if artifacts:
            folder = Path(artifacts)
            folder.mkdir(parents=True, exist_ok=True)
            stem = f'{renderer}-{width}'
            (folder / f'{stem}.json').write_text(json.dumps(metrics, indent=2))
            for theme in (('dark',) if renderer == 'native' else ('light', 'dark')):
                page.evaluate("theme => window.switchTheme('trellum ' + theme)", theme)
                page.screenshot(path=str(folder / f'{stem}-{theme}.png'), full_page=True, animations='disabled')
        assert metrics['overflow'] <= 0, metrics
        for item in metrics['items']:
            assert item['control']['y'] - item['label']['bottom'] >= 2
            assert item['control']['right'] <= item['right'] <= width
            assert item['control']['height'] >= 34
        heights = [item['control']['height'] for item in metrics['items']]
        assert max(heights) - min(heights) <= 1, heights
        for left, right in zip(metrics['items'], metrics['items'][1:]):
            if abs(left['y'] - right['y']) < 1:
                assert right['x'] - left['right'] >= 10
            else:
                assert right['y'] - left['bottom'] >= 10
        for action in metrics['actions']:
            assert action['height'] <= action['lineHeight'] + 1
        assert metrics['kpi']['y'] > metrics['bar']['bottom']
        # Real searchable multi-select and date picker continue to filter together.
        page.locator('.ss-main').first.click()
        popup = page.locator('.ss-content.ss-open-below,.ss-content.ss-open-above').last
        popup.locator('input').fill('A long')
        popup.locator('.ss-option').filter(has_text='A long').click()
        expect(page.locator('.fw-kpi-value')).to_have_text('40')
        expect(page.locator('.fw-data-table tbody tr')).to_have_count(2)
        page.wait_for_function('JSON.stringify(Object.values(window._chartInstances)[0].data.datasets[0].data) === "[10,30]"')
        page.locator('h2').first.click()
        page.evaluate('scrollTo(0, 0)')
        page.locator('.fw-date-trigger').click()
        popover = page.locator('.fw-date-popover.open')
        bounds = popover.bounding_box()
        assert bounds['x'] >= 0 and bounds['x'] + bounds['width'] <= width
        assert bounds['y'] >= 0 and bounds['y'] + bounds['height'] <= height
        if artifacts:
            page.screenshot(path=str(Path(artifacts) / f'{renderer}-{width}-date-open.png'), animations='disabled')
        page.locator('input[data-edge="max"]').fill('2026-01-01')
        page.locator('input[data-edge="max"]').dispatch_event('change')
        expect(page.locator('.fw-kpi-value')).to_have_text('10')
        expect(page.locator('.fw-data-table tbody tr')).to_have_count(1)
        page.wait_for_function('JSON.stringify(Object.values(window._chartInstances)[0].data.datasets[0].data) === "[10]"')
        page.get_by_role('button', name='All', exact=True).click()
        page.locator('.fw-date-trigger').click()
        page.locator('[data-action="clear-all"]').first.click()
        expect(page.locator('.fw-kpi-value')).to_have_text('100')
        page.locator('[data-action="select-all"]').first.click()
        expect(page.locator('.fw-kpi-value')).to_have_text('100')
        assert _geometry(page)['overflow'] <= 0
        assert errors == []
        browser.close()
