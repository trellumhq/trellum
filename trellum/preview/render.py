"""Trusted reconstruction with native engines and fixed embedded assets only."""
from __future__ import annotations

import json
from html import escape
from pathlib import Path

import orjson

from trellum.assets import load_css, load_js
from trellum.components import (
    AreaChart,
    BarChart,
    ComboChart,
    ComparisonTable,
    DataSource,
    DataTable,
    DoughnutChart,
    Grid,
    KpiRow,
    LineChart,
    Panel,
    ScatterChart,
    Section,
    StackedBar,
    TreemapChart,
)
from trellum.components.base import RenderContext, collect_asset_parts
from trellum.components.controls import Dropdown, Toggle
from trellum.components.filterable import FilterBar
from trellum.components.filters.date_range import DateRangeFilter
from trellum.components.filters.dropdown import DropdownFilter
from trellum.components.filters.slider import SliderFilter
from trellum.components.filters.toggle import ToggleFilter
from trellum.components.header import ReportHeader
from trellum.components.kpis import KpiCard
from trellum.licensing import embedded_source_notice_html
from trellum.preview.native import THEMES, reconstruct
from trellum.rendering.sections import _render_section_list
from trellum.review.inject import native_overlay_js
from trellum.themes import DEFAULT_THEME_NAME
from trellum.validation.private_preview import MAX_BYTES, fail, validate_preview

# This list intentionally excludes the normal data loader, URL state sync,
# live query, auto-refresh, host hooks, export, chunk loading and review code.
_RUNTIME = ('storage', 'formatters', 'theme', 'chart_defaults', 'annotations',
            'month_context', 'monthly_averages', 'filter_engine', 'cross_filter', 'color_registry',
            'aggregate', 'live_wrap', 'ui_handlers')
_VENDOR = ('chart.umd.min.js', 'hammer.min.js', 'chartjs-plugin-zoom.min.js',
           'chartjs-plugin-annotation.min.js', 'chartjs-plugin-datalabels.min.js',
           'chartjs-chart-treemap.min.js',
           'slimselect.min.js', 'nouislider.min.js')
_VENDOR_DIR = Path(__file__).resolve().parents[1] / 'static' / 'vendor'

_BOOTSTRAP = """
window._reportData = JSON.parse(document.getElementById('fw-preview-data').textContent);
(function() {
    var comps = window._reportData.components;
    var chrome = document.querySelector('.fw-report-chrome');
    function measureChrome() {
        var height = chrome.getBoundingClientRect().height;
        document.documentElement.style.setProperty('--fw-header-h', height + 'px');
        document.documentElement.style.setProperty('--fw-metadata-h', '0px');
        document.documentElement.style.setProperty('--fw-sticky-offset', height + 'px');
    }
    measureChrome();
    new ResizeObserver(measureChrome).observe(chrome);
    window._buildAnnoToggleBar();
    ['data_source', 'filter_bar', 'kpi', 'kpi_row_live', 'chart', 'doughnut', 'treemap', 'scatter', 'table'].forEach(function(type) {
        Object.keys(comps).forEach(function(id) {
            var cfg = comps[id];
            if (cfg.type === type) window._fwRenderers[type](id, cfg);
        });
    });
    window._fwPreviewReady = true;
})();
"""


def _script(source):
    # All source here is installed package code, never a manifest string.
    return '<script>\n' + source.replace('</script', '<\\/script') + '\n</script>'


def render_preview(document) -> str:
    """Revalidate hostile JSON and return self-contained native preview HTML.

    Run in a pristine trusted package process, without report code or project
    plugins imported. No files, network requests or report Python are needed.
    This function does not establish provenance, execution containment or a
    browser origin boundary; those are controller responsibilities.
    """
    doc = validate_preview(document)
    sections = reconstruct(doc)
    theme_name = doc.get('theme', DEFAULT_THEME_NAME)
    theme = THEMES[theme_name]
    ctx = RenderContext(theme, plain_text=True, filter_factories={
        'dropdown': DropdownFilter, 'date_range': DateRangeFilter, 'toggle': ToggleFilter, 'slider': SliderFilter,
    })
    sections_html = ''.join(_render_section_list(sections, ctx))
    header = ReportHeader(name=doc['title'], subtitle=doc['subtitle']).render_html(ctx)
    # FilterBar's ordinary assets consult the extensible filter registry. The
    # restricted profile instead names these exact reviewed native plugins.
    types = ctx._seen_types - {FilterBar}
    css, _ = collect_asset_parts(types)
    css = [(_VENDOR_DIR / 'slimselect.css').read_text(encoding='utf-8'),
           (_VENDOR_DIR / 'nouislider.min.css').read_text(encoding='utf-8'),
           *css, ReportHeader.css(), Dropdown.css(), Toggle.css(),
           load_css('components/filter_bar.css'), DateRangeFilter.css(), SliderFilter.css()]
    css.append(load_css('review.css'))
    theme_css = theme.to_css_vars(f'[data-theme="{theme_name}"]')
    base_css = load_css('base.css')
    palettes = {name: {'chart_colors': theme.chart_colors, 'grid_color': theme.grid_color,
                       'tick_color': theme.tick_color} for name, theme in THEMES.items()}
    # Read the validated choice from HTML so executable assets have one fixed hash.
    runtime = ('(function(){"use strict";var key=document.documentElement.dataset.theme;'
               'var _fwConfig={defaultTheme:key,refreshMs:0,themes:{[key]:'
               + json.dumps(palettes) + '[key]}};\n')
    runtime += '\n'.join(load_js(f'runtime/{name}.js') for name in _RUNTIME) + '\n})();'
    report_data = {'components': ctx.component_data, **ctx.raw_data_blocks}
    if 'events' in doc:
        report_data['_events'] = doc['events']
    # JSON in a script text node needs HTML-safe encoding, not HTML entities.
    encoded = orjson.dumps(report_data, option=orjson.OPT_SERIALIZE_NUMPY).decode('utf-8')
    encoded = (encoded.replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
               .replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))
    if len(encoded.encode('utf-8')) > MAX_BYTES:
        fail('$', 'encoded native data exceeds 8 MiB', 'resource-limit')
    vendors = '\n'.join(_script((_VENDOR_DIR / name).read_text(encoding='utf-8')) for name in _VENDOR)
    # One fixed executable asset set across native documents. A checked-in hash
    # manifest lets hosts authorize precisely this installed code even when a
    # srcdoc frame inherits the surrounding page's enforced CSP.
    _, fixed_js = collect_asset_parts({
        DataSource, DataTable, ComparisonTable, Grid, KpiRow, KpiCard,
        LineChart, BarChart, StackedBar, ComboChart, AreaChart, DoughnutChart,
        Panel, ScatterChart, Section, TreemapChart,
    })
    fixed_js += [DropdownFilter.client_js(), DateRangeFilter.client_js(), ToggleFilter.client_js(),
                 SliderFilter.client_js(), load_js('components/filter_bar.js')]
    assets = '\n'.join(_script(source) for source in fixed_js)
    interaction = native_overlay_js()
    init = _script('window._fwHasHost=false;window._chartInstances={};window._fwRenderers={};')
    return (f'<!DOCTYPE html><html lang="en" data-theme="{theme_name}"><head>'
            f'<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(doc["title"])}</title><style>{theme_css}\n{base_css}\n'
            + '\n'.join(css) + '</style></head><body><div class="fw-report-chrome">' + header + '</div>'
            + '<div class="fw-container">' + sections_html + '</div>'
            + embedded_source_notice_html()
            + vendors + init + _script(runtime) + assets
            + '<script id="fw-preview-data" type="application/json">' + encoded + '</script>'
            + _script(_BOOTSTRAP) + _script(interaction) + '</body></html>')
