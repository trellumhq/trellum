"""Restricted native preview: hostile transport, exact schema and native parity."""
import copy
import json
import re
from datetime import date

import pandas as pd
import pytest

from trellum.components import (
    BarChart,
    DataSource,
    DataTable,
    FilterBar,
    Grid,
    KpiRow,
    LineChart,
    Panel,
    Section,
)
from trellum.preview import PreviewError, export_preview, render_preview, validate_preview
from trellum.preview.native import reconstruct
from trellum.report import ReportContext
from trellum.validation.private_preview import MAX_BYTES, MAX_CELLS

HOSTILE = '</script><img src="https://invalid.example/leak" onerror="window.pwned=1"> & "\' <style>*{background:url(https://invalid.example/css)}</style>'


def synthetic_context():
    ctx = ReportContext({'name': 'Native synthetic preview'}, 'synthetic', '/unused')
    frame = pd.DataFrame({
        'day': [date(2026, 1, 1), date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 2)],
        'group': ['A', 'B', 'A', 'B'], 'value': [10, 20, 30, 40],
        'note': [HOSTILE, 'beta', 'alpha', '__proto__'], 'flag': [True, False, True, False],
    })
    ctx.set_header(subtitle='Synthetic data; native engines')
    ctx.add_section('', [DataSource('daily', frame), FilterBar('daily', frame, [
        {'column': 'group', 'label': 'Group'}, {'column': 'day', 'type': 'date_range', 'label': 'Day'},
    ])])
    ctx.add_section('Results', [
        KpiRow([{'label': 'Total', 'column': 'value', 'agg': 'sum', 'format': 'number'}], dataset_id='daily'),
        Grid([Panel([LineChart(frame, 'day', 'value', title='Daily values', dataset_id='daily')]),
              Panel([DataTable(frame, 'Rows', columns=['day', 'group', 'value', 'note'],
                               dataset_id='daily', sortable=True, searchable=True)], title='Rows')],
             columns=2),
    ])
    return ctx


def ratio_context():
    ctx = ReportContext({'name': 'Return rate by category'}, 'returns', '/unused')
    frame = pd.DataFrame({
        'category': ['Footwear', 'Footwear', 'Tops'], 'channel': ['Direct', 'Email', 'Email'],
        'discount': [0.0, 0.25, 0.25], 'returned': [1, 3, 2], 'orders': [2, 8, 0],
    })
    ctx.add_section('Returns', [
        DataSource('orders', frame),
        FilterBar('orders', frame, [
            {'column': 'channel'},
            {'column': 'discount', 'type': 'slider', 'format': 'percent', 'label': 'Discount %'},
        ]),
        BarChart(frame, 'category', title='Return rate', dataset_id='orders',
                 ratios=[{'numerator': 'returned', 'denominator': 'orders', 'label': 'Return rate'}],
                 y_format='percent'),
    ])
    return ctx


@pytest.mark.parametrize(('target', 'changes', 'problem'), [
    ('ratio', {'denominator': None}, 'expected text'),
    ('ratio', {'denominator': 'channel'}, 'numeric column'),
    ('ratio', {'denominator': 'missing'}, 'actual frame'),
    ('ratio', {'callback': HOSTILE}, 'unsupported fields'),
    ('ratio', {'label': 'x' * 513}, 'at most 512'),
    ('slider', {'column': 'category'}, 'numeric column'),
    ('slider', {'default_min': -1}, 'finite number'),
    ('slider', {'default_min': 0.2, 'default_max': 0.1}, 'finite number'),
    ('slider', {'format': HOSTILE}, 'expected one of'),
    ('slider', {'values': [0, 1]}, 'unsupported fields'),
])
def test_native_ratio_and_slider_reject_invalid_configuration(target, changes, problem):
    doc = validate_preview(export_preview(ratio_context()))
    _, filters, chart = doc['sections'][0]['components']
    if target == 'ratio':
        chart['options']['ratios'][0].update(changes)
    else:
        filters['options']['filters'][1].update(changes)
    with pytest.raises(PreviewError, match=problem):
        render_preview(doc)


def test_native_ratio_requires_denominator_and_bound_source():
    doc = validate_preview(export_preview(ratio_context()))
    chart = doc['sections'][0]['components'][2]['options']
    ratio = chart['ratios'][0]
    del ratio['denominator']
    with pytest.raises(PreviewError, match='missing fields: denominator'):
        validate_preview(doc)
    ratio['denominator'] = 'orders'
    chart['dataset_id'] = None
    with pytest.raises(PreviewError, match='require a bound'):
        validate_preview(doc)
    chart['dataset_id'] = 's1'
    chart['ratios'] = None
    with pytest.raises(PreviewError, match=r'options\.y: column must exist'):
        validate_preview(doc)


def document():
    return validate_preview(export_preview(synthetic_context()))


def components(doc):
    def walk(nodes):
        for n in nodes:
            yield n
            yield from walk(n.get('children', []))
    return list(walk([n for s in doc['sections'] for n in s['components']]))


def test_export_native_tree_and_actual_frames():
    ctx = synthetic_context()
    chart = ctx.sections[1]['components'][1].children[0].children[0]
    chart.df = chart.df.iloc[:2].copy()
    payload = export_preview(ctx)
    doc = validate_preview(payload)
    assert len(doc['datasets']) == 2
    line = next(n for n in components(doc) if n['type'] == 'LineChart')
    assert line['options']['df'] == 'd2'
    assert len(doc['datasets'][1]['rows']) == 2
    rebuilt = reconstruct(doc)
    new_chart = rebuilt[1]['components'][1].children[0].children[0]
    assert type(new_chart) is LineChart
    assert list(new_chart.df['value']) == [10, 20]
    assert new_chart.dataset_id == 's1'
    assert HOSTILE in doc['datasets'][0]['rows'][0]
    assert 'source' not in doc and 'provenance' not in doc


def test_plain_text_policy_covers_shell_sections_panels_chart_and_data(monkeypatch):
    ctx = synthetic_context()
    ctx.config['name'] = HOSTILE
    ctx.set_header(subtitle=HOSTILE)
    ctx.sections[1]['title'] = HOSTILE
    panel = ctx.sections[1]['components'][1].children[0]
    panel.title = HOSTILE
    panel.children[0].title = HOSTILE
    ctx.add_section('', [Section(HOSTILE, [Panel([], title=HOSTILE)], collapsible=True)])
    # Trusted rendering must not consult project discovery or extension registries.
    import trellum.components.filters
    import trellum.project
    def forbidden(*args, **kwargs):
        raise AssertionError('project discovery/registry must not run')
    monkeypatch.setattr(trellum.project, 'load_extensions', forbidden)
    monkeypatch.setattr(trellum.project, 'load_project_config', forbidden)
    monkeypatch.setattr(trellum.components.filters, 'get_all_filters', forbidden)
    html = render_preview(export_preview(ctx))
    assert HOSTILE not in html
    assert '&lt;/script&gt;&lt;img' in html
    assert '\\u003c/script\\u003e' in html
    assert '<img src="https://invalid.example' not in html
    assert 'id="sec-preview-1"' in html
    assert 'fwReloadBtn' not in html
    assert 'src="/_vendor/' not in html
    markup = html.split('<script>')[0]
    assert 'data-csv-target=' not in markup and 'data-csv-chart=' not in markup
    assert 'fw-share-btn"' not in html
    assert 'fetch(\'data.json' not in html


@pytest.mark.parametrize('raw', [b'{', b'[]', b'null', b'\xff', b'{"version":1,"version":1}',
    b'{"version":NaN}', b'{"version":Infinity}', b'{"version":9007199254740992}',
    b'[' * 41 + b']' * 41, b'"' + b'\\' * 4 + b'" junk'])
def test_invalid_transport(raw):
    with pytest.raises(PreviewError):
        validate_preview(raw)


@pytest.mark.heavy
def test_dictionary_transport_stops_shared_container_expansion(monkeypatch):
    from trellum.validation import private_preview

    # A small object graph represents gigabytes when aliases are expanded.
    # Guard the standard encoder so a regressed implementation fails without
    # allocating that expansion in the test process.
    dumps = json.dumps
    def bounded_scalar(value, *args, **kwargs):
        assert type(value) not in (dict, list)
        assert type(value) is not str or len(value) <= 4096
        return dumps(value, *args, **kwargs)
    monkeypatch.setattr(private_preview.json, 'dumps', bounded_scalar)
    shared = ['x' * 4096]
    for _ in range(24):
        shared = [shared, shared]
    with pytest.raises(PreviewError) as exc:
        validate_preview({'value': shared})
    assert exc.value.code == 'resource-limit'


def test_dictionary_transport_rejects_cycles_and_excessive_depth():
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(PreviewError, match='cyclic'):
        validate_preview({'value': cyclic})
    nested = []
    for _ in range(40):
        nested = [nested]
    with pytest.raises(PreviewError, match='nesting'):
        validate_preview({'value': nested})


@pytest.mark.parametrize('mutation', [
    lambda d: d.update(version=True), lambda d: d.update(version=2),
    lambda d: d.update(provenance={'verified': True}),
    lambda d: d.update(_scopeFiles={'x':'https://invalid.example'}),
    lambda d: d.update(_chunk_manifests={}), lambda d: d.update(raw_data={}),
    lambda d: d.update(theme='/tmp/evil.py'), lambda d: d.update(loader='data.json'),
    lambda d: d['datasets'][0].update(path='https://invalid.example'),
    lambda d: d['datasets'][0]['rows'][0].__setitem__(2, True),
    lambda d: d['datasets'][0]['rows'][0].__setitem__(2, 1e309),
    lambda d: d['datasets'][0]['rows'][0].__setitem__(2, 1_000_000_001),
    lambda d: d['datasets'][0]['rows'][0].__setitem__(2, {}),
    lambda d: d['datasets'][0]['rows'][0].__setitem__(0, '2026-99-01'),
    lambda d: d['datasets'][0]['rows'][0].__setitem__(4, 'true'),
    lambda d: d['datasets'][0]['rows'][0].append('extra'),
    lambda d: d['datasets'][0]['columns'][0].update(name='__proto__'),
    lambda d: d['datasets'].append(copy.deepcopy(d['datasets'][0])),
    lambda d: d['sections'][0]['components'][0]['options'].update(df='missing'),
    lambda d: d['sections'][0]['components'][1]['options'].update(dataset_id='missing'),
    lambda d: d['sections'][0]['components'][1]['options']['filters'][0].update(type='custom_plugin'),
    lambda d: d['sections'][0]['components'][1]['options']['filters'][0].update(placeholder=HOSTILE),
    lambda d: d['sections'][0]['components'][1]['options']['filters'][1].update(presets=[{'days':'" onfocus=x', 'label':HOSTILE}]),
    lambda d: d['sections'][0]['components'][1]['options']['filters'][1].update(column='note'),
    lambda d: d['sections'][0]['components'][1]['options']['filters'][0].update(column='value'),
    lambda d: d['sections'][0]['components'][1]['options']['filters'][0].update(column='flag'),
    lambda d: d['sections'][0]['components'][0].update(type='RawHTML'),
    lambda d: d['sections'][0]['components'][0].update(children=[]),
    lambda d: d['sections'][0]['components'].append(HOSTILE),
    lambda d: d['sections'][0]['components'][0]['options'].update(chunk_by='month'),
    lambda d: next(n for n in components(d) if n['type'] == 'DataTable')['options'].update(columns=False),
    lambda d: d['sections'][1]['components'][1]['options'].update(columns=float('inf')),
    lambda d: d['sections'][1]['components'][1]['options'].update(min_width='1; background:url(https://invalid.example)'),
    lambda d: d['sections'][1]['components'][1]['options'].update(columns=True),
    lambda d: d['sections'][1]['components'][0]['options']['kpis'][0].update(metric='../custom'),
    lambda d: d['sections'][1]['components'][0]['options']['kpis'][0].update(column='note'),
])
def test_forged_document_rejected(mutation):
    doc = document()
    mutation(doc)
    with pytest.raises(PreviewError) as exc:
        render_preview(doc)
    assert exc.value.path.startswith('$') and exc.value.code


def test_native_metric_name_is_metadata_and_requires_explicit_operands(monkeypatch):
    doc = document()
    kpi = doc['sections'][1]['components'][0]['options']['kpis'][0]
    kpi['metric'] = 'custom'

    def reject_lookup(*args, **kwargs):
        raise AssertionError('Native previews must not resolve metric names from the host catalog')

    monkeypatch.setattr('trellum.metrics.expand_claim', reject_lookup)
    assert 'custom' in render_preview(doc)
    del kpi['column']
    with pytest.raises(PreviewError, match='requires a numeric column'):
        render_preview(doc)


@pytest.mark.parametrize('options', [
    {'colors': ['red']}, {'colors': ['url(https://invalid.example)']},
    {'colors': ['#ffffff;anything']}, {'height': '1px" onfocus="x'},
    {'x': 'missing'}, {'y': 'note'}, {'y_min': float('inf')}, {'tension': -1},
    {'header_summary': {'label':HOSTILE}}, {'stack_by_options': {HOSTILE:'group'}},
    {'toggle_target': HOSTILE}, {'callbacks': {'onClick':'alert(1)'}},
])
def test_chart_options_are_exactly_audited(options):
    doc = document()
    line = next(n for n in components(doc) if n['type'] == 'LineChart')
    line['options'].update(options)
    with pytest.raises(PreviewError):
        validate_preview(doc)


@pytest.mark.heavy
def test_native_preview_json_byte_limit():
    limit = 8 * 1024 * 1024
    payload = export_preview(synthetic_context())
    at_limit = payload + b' ' * (limit - len(payload))
    assert validate_preview(at_limit) == validate_preview(payload)
    assert 'Native synthetic preview' in render_preview(at_limit)

    above_limit = at_limit + b' '
    for read_preview in (validate_preview, render_preview):
        with pytest.raises(PreviewError, match=f'JSON exceeds {limit} bytes') as exc:
            read_preview(above_limit)
        assert exc.value.code == 'resource-limit'
        assert exc.value.path == '$'


def test_limits_and_no_silent_sampling():
    with pytest.raises(PreviewError, match='bytes'):
        validate_preview(b' ' * (MAX_BYTES + 1))
    doc = document()
    doc['datasets'] = [{'id':f'd{i+1}', 'columns':[{'name':'v','type':'number'}], 'rows':[]} for i in range(9)]
    with pytest.raises(PreviewError):
        validate_preview(doc)
    doc = document()
    doc['sections'][1]['components'] = [copy.deepcopy(doc['sections'][1]['components'][0]) for _ in range(101)]
    with pytest.raises(PreviewError):
        validate_preview(doc)
    doc = document()
    child = {'type':'Panel', 'options':{}, 'children':[]}
    for _ in range(8):
        child = {'type':'Panel', 'options':{}, 'children':[child]}
    doc['sections'][1]['components'] = [child]
    with pytest.raises(PreviewError, match='nesting'):
        validate_preview(doc)
    ctx = synthetic_context()
    source = ctx.sections[0]['components'][0]
    source.df = pd.DataFrame({'group':[str(i) for i in range(501)]})
    ctx.sections[0]['components'][1].df = source.df
    ctx.sections[0]['components'][1].filters = [{'column':'group'}]
    with pytest.raises(PreviewError, match='500 choices'):
        export_preview(ctx)


@pytest.mark.heavy
def test_total_cell_limit():
    doc = {'version':1, 'title':'Limit', 'subtitle':'', 'sections':[], 'datasets':[
        {'id':'d1', 'columns':[{'name':'v','type':'number'}], 'rows':[[1]] * MAX_CELLS},
        {'id':'d2', 'columns':[{'name':'v','type':'number'}], 'rows':[[1]]},
    ]}
    with pytest.raises(PreviewError, match='total cells'):
        validate_preview(doc)


def test_render_revalidates_mutable_validated_result():
    accepted = document()
    accepted['sections'][0]['components'][0]['options']['file'] = 'https://invalid.example'
    with pytest.raises(PreviewError, match='file'):
        render_preview(accepted)


@pytest.mark.parametrize('change,match', [
    (lambda c: c.set_custom_output('<script>alert(1)</script>'), 'custom output'),
    (lambda c: c.set_scope('x'), 'scopes'),
    (lambda c: c.sections[0]['components'].append('<b>hello</b>'), 'str'),
    (lambda c: setattr(c.sections[0]['components'][0], 'chunk_by', 'month'), 'chunk_by'),
    (lambda c: setattr(c.sections[1]['components'][1].children[0].children[0], 'stack_by', 'group'), 'stack_by'),
])
def test_export_unsupported_content_is_actionable(change, match):
    ctx = synthetic_context()
    change(ctx)
    with pytest.raises(PreviewError, match=match):
        export_preview(ctx)


def test_plain_policy_is_opt_in():
    from trellum.components.base import RenderContext
    from trellum.themes.dark import DarkTheme
    ordinary = RenderContext(DarkTheme)
    restricted = RenderContext(DarkTheme, plain_text=True)
    assert '<b>' in ordinary.render_child(Panel([], title='<b>hello</b>'))
    assert '&lt;b&gt;' in restricted.render_child(Panel([], title='<b>hello</b>'))
    assert ordinary.render_child('<b>custom</b>') == '<b>custom</b>'
    with pytest.raises(ValueError, match='native components'):
        restricted.render_child('<b>custom</b>')


@pytest.mark.heavy
def test_trusted_renderer_import_boundary_and_project_discovery(tmp_path):
    import os
    import subprocess
    import sys

    # The trusted process receives bytes only. Adjacent generated project code
    # and theme/component files must remain inert, including at import time.
    for name in ('generate.py', 'themes.py', 'components.py'):
        (tmp_path / name).write_text('raise RuntimeError("generated project code executed")\n')
    (tmp_path / 'config.yaml').write_text('extensions:\n  scripts: [https://invalid.example/evil.js]\ntheme: evil\n')
    probe = """
import importlib.abc
import sys
class RejectHost(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'apps', 'django', 'trellum_portal', 'generate', 'themes', 'components'}:
            raise AssertionError('forbidden import: ' + fullname)
sys.meta_path.insert(0, RejectHost())
from trellum.preview import render_preview
html = render_preview(sys.stdin.buffer.read())
assert 'https://invalid.example/evil.js' not in html
print(len(html))
"""
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p)}
    result = subprocess.run([sys.executable, '-c', probe], input=export_preview(synthetic_context()),
                            cwd=tmp_path, env=env, capture_output=True, timeout=30, check=True)
    assert int(result.stdout) > 1000


def test_nullable_types_and_static_native_snapshot():
    ctx = ReportContext({'name':'Nullable snapshots'}, 'nullable', '/unused')
    frame = pd.DataFrame({'amount': pd.Series([1, None, 3], dtype='Float64'),
                          'flag': pd.Series([None, None, None], dtype='boolean'),
                          'day': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-03'])})
    ctx.add_section('Snapshot', [
        KpiRow([{'label':'Supplied', 'value':12.5, 'format':'currency'}]),
        LineChart(frame, 'day', 'amount', static=True, colors=['#123456']),
        DataTable(frame, 'Supplied rows', static=True, sortable=True, searchable=True),
    ])
    payload = export_preview(ctx)
    doc = validate_preview(payload)
    assert doc['datasets'][0]['columns'][1]['type'] == 'boolean'
    assert doc['datasets'][0]['rows'][1] == [None, None, '2026-01-02']
    assert '<canvas' in render_preview(payload)


@pytest.mark.parametrize('static', [False, True])
def test_explicit_dataset_binding_shares_data_even_for_static_components(static):
    ctx = synthetic_context()
    for panel in ctx.sections[1]['components'][1].children:
        panel.children[0].static = static
    html = render_preview(export_preview(ctx))
    match = re.search(r'<script id="fw-preview-data" type="application/json">(.*?)</script>', html, re.S)
    data = json.loads(match[1])
    consumers = [cfg for cfg in data['components'].values() if cfg['type'] in {'chart', 'table'}]
    assert len(consumers) == 2
    for cfg in consumers:
        assert cfg['dataset_id'] == 's1'
        assert not {'rows', 'rawRows', 'labels', 'datasets'} & cfg.keys()


def test_embedded_runtime_notice_uses_package_metadata_not_document(monkeypatch):
    from trellum import __version__
    from trellum.licensing import source_url

    monkeypatch.delenv('TRELLUM_SOURCE_URL', raising=False)
    html = render_preview(export_preview(synthetic_context()))
    assert f'Trellum runtime {__version__} is AGPL-3.0-only' in html
    assert f'href="{source_url()}" target="_blank" rel="noopener noreferrer"' in html
    assert 'GNU AFFERO GENERAL PUBLIC LICENSE' in html
    assert 'href="TRELLUM-LICENSE.txt"' not in html


@pytest.mark.heavy
def test_expanded_reference_and_encoded_payload_limits():
    # Valid individual datasets cannot be multiplied into unbounded output.
    doc = {'version':1, 'title':'Expansion', 'subtitle':'', 'datasets':[
        {'id':'d1', 'columns':[{'name':'v','type':'string'}], 'rows':[['<' * 4096 + str(i)] for i in range(400)]},
    ], 'sections':[{'title':'', 'collapsible':False, 'default_collapsed':False, 'components':[
        {'type':'DataTable', 'options':{'df':'d1', 'title':'Rows'}},
    ]}]}
    # Keep each cell inside its own text ceiling while defeating dictionary
    # compression; escaping HTML delimiters expands the accepted data bytes.
    doc['datasets'][0]['rows'] = [['<' * 4090 + str(i)] for i in range(400)]
    validate_preview(doc)
    with pytest.raises(PreviewError, match='encoded native data'):
        render_preview(doc)
    doc['sections'][0]['components'] *= 8
    with pytest.raises(PreviewError, match='expanded native data'):
        validate_preview(doc)


def test_expanded_chart_and_comparison_components_escape_hostile_text():
    from trellum.components import (
        AreaChart,
        BarChart,
        ComboChart,
        ComparisonTable,
        DoughnutChart,
        StackedBar,
    )
    from trellum.preview.worker import prepare

    ctx = ReportContext({'name': 'Expanded native preview'}, 'expanded', '/unused')
    df = pd.DataFrame({
        'day': [date(2026, 1, 1), date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 2)],
        'group': ['A', 'B', 'A', 'B'],
        'val': [10.0, 20.0, 30.0, 40.0],
        'val2': [2.0, 4.0, 6.0, 8.0],
        'delta': [0.15, -0.05, 0.25, -0.10],
    })
    ctx.set_header(subtitle='Expanded chart types')
    ctx.add_section('', [
        DataSource('primary', df),
        DataSource('secondary', df),
        FilterBar('primary', df, [
            {'column': 'day', 'type': 'date_range', 'label': 'Day'},
            {'column': 'group', 'type': 'toggle', 'label': HOSTILE},
        ], propagate_to={'secondary': {'group': 'group'}}),
    ])
    ctx.add_section('Analysis', [
        KpiRow([{'label': 'Total', 'column': 'val', 'agg': 'sum', 'format': 'number'}], dataset_id='primary'),
        Grid([
            BarChart(df, 'group', 'val', title=HOSTILE, dataset_id='primary', horizontal=True, sort='desc', show_values=True, header_context=HOSTILE),
            StackedBar(df, 'day', ['val'], title=HOSTILE, dataset_id='primary', stack_by='group', stack_by_options={HOSTILE: 'group'}, normalize_toggle=True, header_context=HOSTILE),
            ComboChart(df, 'day', ['val'], ['val2'], title=HOSTILE, dataset_id='primary', left_axis_label='EUR', right_axis_label='Count', header_context=HOSTILE),
            AreaChart(df, 'day', ['val'], title=HOSTILE, dataset_id='primary', stacked=True, header_context=HOSTILE),
            DoughnutChart(df, 'group', 'val', title=HOSTILE, dataset_id='primary', center_total=True, center_label='Total', header_context=HOSTILE),
        ], columns=2),
        ComparisonTable(df, HOSTILE, 'val', ['delta'], dataset_id='secondary', row_limit=20),
    ])
    payload = export_preview(ctx)
    prepared = prepare(payload)
    html = prepared['html']
    assert HOSTILE not in html
    assert 'data-csv-chart=' not in html.split('<script>')[0]
    assert 'fw-doughnut' in html and 'fw-toggle-group' in html

    # Invalid propagate_to target or mismatched column type must be rejected.
    doc = validate_preview(payload)
    fbar = doc['sections'][0]['components'][2]
    fbar['options']['propagate_to'] = {'s99': {'group': 'group'}}
    with pytest.raises(PreviewError, match='propagate_to'):
        validate_preview(doc)
    fbar['options']['propagate_to'] = {'s2': {'group': 'val'}}
    with pytest.raises(PreviewError, match='matching types'):
        validate_preview(doc)


@pytest.mark.parametrize(('kind', 'options', 'error'), [
    ('KpiCard', {'label': 'Profit', 'value': 9, 'card_id': HOSTILE}, 'unsupported fields'),
    ('KpiCard', {'label': 'Profit', 'value': 9, 'delta_direction': HOSTILE}, 'expected one of'),
    ('ScatterChart', {'df': 'd1', 'x': 'value', 'y': 'value', 'trend_line': {}}, 'unsupported fields'),
    ('TreemapChart', {'df': 'd1', 'dataset_id': 's1', 'group_cols': ['group'], 'value': 'value',
                      'color_col': 'note'}, 'unsupported fields'),
    ('DoughnutChart', {'df': 'd1', 'title': 'Mix', 'label': 'group', 'value': 'value',
                       'cross_filter': True}, 'requires a bound'),
    ('LineChart', {'df': 'd1', 'x': 'day', 'y': '', 'ratios': [
        {'numerator': 'value', 'denominator': 'group', 'label': 'Rate'}], 'dataset_id': 's1'},
     'requires a numeric column'),
    ('ComparisonTable', {'df': 'd1', 'title': 'Profit', 'value_col': 'value', 'compare_cols': ['value'],
                         'conditional_formats': {'value': [{'op': '>', 'value': 0, 'color': 'red;display:none'}]}},
     'expected a six-digit hex'),
])
def test_new_native_options_reject_unreviewed_definitions(kind, options, error):
    doc = validate_preview(export_preview(synthetic_context()))
    doc['sections'][-1]['components'].append({'type': kind, 'options': options})
    with pytest.raises(PreviewError, match=error):
        render_preview(doc)


def test_native_event_labels_are_text_and_event_types_are_closed():
    from trellum.preview.worker import prepare

    doc = validate_preview(export_preview(synthetic_context()))
    doc['events'] = [{'type': 'incident', 'date': '2026-01-02', 'label': HOSTILE, 'default_visible': True}]
    html = prepare(doc)['html']
    assert '<img src="https://invalid.example/leak"' not in html
    assert "img-src &#x27;none&#x27;" in html
    for changes in ({'type': '__proto__'}, {'type': HOSTILE}, {'url': 'https://invalid.example'},
                    {'date': '2026-19-05'}, {'default_visible': 1}):
        with pytest.raises(PreviewError):
            render_preview({**doc, 'events': [{**doc['events'][0], **changes}]})


@pytest.mark.parametrize("bound", [False, True], ids=["inline", "bound"])
def test_treemap_native_rows_require_bound_source_before_rendering(bound):
    from trellum.components import TreemapChart
    frame = pd.DataFrame({"group": ["A", "B"], "value": [10, 20]})
    report = ReportContext({"name": "Treemap rows"}, "synthetic", "/unused")
    if bound:
        report.add_section("", [DataSource("mix", frame)])
    report.add_section("Mix", [TreemapChart(frame, ["group"], "value", title="Mix",
                                              dataset_id="mix" if bound else None)])
    if not bound:
        with pytest.raises(PreviewError, match="treemap requires a bound DataSource"):
            export_preview(report)
        return
    payload = export_preview(report)
    document = validate_preview(payload)
    assert document["sections"][-1]["components"][0]["type"] == "TreemapChart"
    assert "fw-treemap" in render_preview(payload)
