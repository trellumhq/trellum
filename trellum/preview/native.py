"""Fixed native factories and export from the ordinary ReportContext tree."""
from __future__ import annotations

import json
from dataclasses import MISSING, fields
from datetime import date, datetime

import numpy as np
import pandas as pd

from trellum.components.charts.bar import BarChart, ComboChart, StackedBar
from trellum.components.charts.doughnut import DoughnutChart
from trellum.components.charts.line_area import AreaChart, LineChart
from trellum.components.charts.scatter import ScatterChart
from trellum.components.charts.treemap import TreemapChart
from trellum.components.filterable import DataSource, FilterBar
from trellum.components.kpis import KpiCard, KpiRow
from trellum.components.layout import Grid, Panel, Section
from trellum.components.tables import ComparisonTable, DataTable
from trellum.report import ReportContext
from trellum.themes import BUILTIN_THEMES, DEFAULT_THEME_NAME
from trellum.validation.private_preview import (
    CONTAINERS,
    EVENT_TYPES,
    PREVIEW_THEMES,
    MAX_CELLS,
    MAX_DATASETS,
    OPTIONS,
    VERSION,
    fail,
    validate_events,
    validate_preview,
)

FACTORIES = {c.__name__: c for c in (
    DataSource, FilterBar, Section, Panel, Grid, KpiCard, KpiRow,
    LineChart, BarChart, StackedBar, ComboChart, AreaChart, DoughnutChart,
    TreemapChart, ScatterChart, DataTable, ComparisonTable,
)}


THEMES = {name: BUILTIN_THEMES[name] for name in PREVIEW_THEMES}


def _check_context(ctx):
    if type(ctx) is not ReportContext:
        fail('$', 'export requires an exact native ReportContext', 'unsupported-content')
    for name, value in (('custom output', ctx.custom_html is not None or ctx.custom_data is not None),
                        ('scopes', ctx.has_scopes), ('live queries', bool(ctx.live_queries)),
                        ('custom header', getattr(ctx, '_header_component', None) is not None),
                        ('header metadata', bool(set(ctx.header_meta) - {'subtitle'})),
                        ('report layout', bool(ctx.config.get('layout'))),
                        ('extra libraries', bool(ctx.config.get('extra_cdn'))),
                        ('metric workspace', hasattr(ctx, '_metric_workspace_catalog'))):
        if value:
            fail('$', f'{name} is unsupported in native preview v1', 'unsupported-content')


class _Exporter:
    def __init__(self, metrics):
        self.metrics = metrics
        self.datasets, self.frame_ids, self.source_ids = [], {}, {}
        self.cells = self.count = 0
        self.active = set()

    def dataframe(self, df, path):
        if type(df) is not pd.DataFrame:
            fail(path, 'requires an exact pandas DataFrame', 'unsupported-content')
        if id(df) in self.frame_ids:
            return self.frame_ids[id(df)]
        if not 1 <= len(df.columns) <= 128:
            fail(path, 'DataFrames require 1..128 columns')
        self.cells += df.size
        if self.cells > MAX_CELLS or len(self.datasets) >= MAX_DATASETS:
            fail(path, 'dataset or cell limit exceeded', 'resource-limit')
        if not df.columns.is_unique or not all(type(c) is str for c in df.columns):
            fail(path, 'columns require unique string names')
        def cell(value):
            if value is None or value is pd.NA or value is pd.NaT:
                return None
            if isinstance(value, np.generic):
                value = value.item()
            if isinstance(value, float) and np.isnan(value):
                return None
            if isinstance(value, datetime):
                if value.tzinfo is not None or value.time() != datetime.min.time():
                    fail(path, 'only timezone-free calendar dates are supported', 'unsupported-content')
                return value.date()
            if type(value) not in (str, bool, int, float, date):
                fail(path, f'unsupported cell type {type(value).__name__}', 'unsupported-content')
            return value
        columns, values = [], []
        for name in df.columns:
            vals = [cell(v) for v in df[name]]
            types = {('boolean' if type(v) is bool else 'number' if type(v) in (int, float)
                      else 'date' if type(v) is date else 'string') for v in vals if v is not None}
            if len(types) > 1:
                fail(path, f'column {name!r} has mixed cell types', 'unsupported-content')
            fallback = ('boolean' if pd.api.types.is_bool_dtype(df[name].dtype)
                        else 'number' if pd.api.types.is_numeric_dtype(df[name].dtype)
                        else 'date' if pd.api.types.is_datetime64_any_dtype(df[name].dtype) else 'string')
            columns.append({'name': name, 'type': next(iter(types), fallback)})
            values.append([v.isoformat() if type(v) is date else v for v in vals])
        ref = f'd{len(self.datasets)+1}'
        self.frame_ids[id(df)] = ref
        self.datasets.append({'id': ref, 'columns': columns, 'rows': [list(r) for r in zip(*values)]})
        return ref

    def component(self, c, path, depth=1):
        self.count += 1
        if self.count > 100:
            fail(path, 'component count exceeds 100', 'resource-limit')
        if type(c) not in FACTORIES.values():
            fail(path, f'unsupported native component {type(c).__name__}', 'unsupported-content')
        if depth > 8 or id(c) in self.active:
            fail(path, 'cyclic or excessive component nesting', 'resource-limit')
        self.active.add(id(c))
        kind = type(c).__name__
        allowed = OPTIONS[kind]
        for field in fields(c):
            if field.name in allowed or field.name == 'children':
                continue
            if field.default is not MISSING:
                default = field.default
            elif field.default_factory is not MISSING:
                default = field.default_factory()
            else:
                fail(path, f'unsupported option {kind}.{field.name}', 'unsupported-content')
            if getattr(c, field.name) != default:
                fail(path, f'unsupported option {kind}.{field.name}', 'unsupported-content')
        opts = {key: getattr(c, key) for key in sorted(allowed)}
        if kind == 'KpiCard' and isinstance(opts['value'], np.generic):
            opts['value'] = opts['value'].item()
        if kind == 'KpiRow':
            if type(c.kpis) is not list or any(type(k) is not dict for k in c.kpis):
                fail(path+'.kpis', 'preview KpiRow requires dictionary specs; KpiCard children are unsupported',
                     'unsupported-content')
            opts['kpis'] = []
            for spec in c.kpis:
                if 'metric' in spec:
                    metric = spec['metric']
                    if type(metric) is not str or metric not in self.metrics:
                        fail(path+'.kpis', 'KPI metric requires a definition from the pinned report snapshot',
                             'unsupported-content')
                    definition = self.metrics[metric]
                    if set(spec) & {'agg', 'column', 'numerator', 'denominator'}:
                        fail(path+'.kpis', 'metric aggregation overrides are unsupported', 'unsupported-content')
                    keys = ('label', 'format') if 'value' in spec else (
                        'label', 'format', 'agg', 'column', 'numerator', 'denominator')
                    spec = {**{k: definition[k] for k in keys if k in definition}, **spec}
                opts['kpis'].append(spec)
        if 'df' in opts:
            opts['df'] = self.dataframe(c.df, path+'.df')
        if kind == 'DataSource':
            if type(c.id) is not str or c.id in self.source_ids:
                fail(path+'.id', 'DataSource names must be unique strings')
            self.source_ids[c.id] = opts['id'] = f's{len(self.source_ids)+1}'
        elif opts.get('dataset_id') is not None:
            if type(c.dataset_id) is not str or c.dataset_id not in self.source_ids:
                fail(path+'.dataset_id', 'DataSource must precede its consumers')
            opts['dataset_id'] = self.source_ids[c.dataset_id]
        if kind == 'FilterBar' and opts.get('propagate_to') is not None:
            if type(opts['propagate_to']) is not dict:
                fail(path+'.propagate_to', 'propagate_to must be a mapping')
            mapped = {}
            for target_ds, col_map in opts['propagate_to'].items():
                if type(target_ds) is not str or target_ds not in self.source_ids:
                    fail(path+'.propagate_to', 'propagate_to target DataSource must precede FilterBar')
                mapped[self.source_ids[target_ds]] = col_map
            opts['propagate_to'] = mapped
        result = {'type': kind, 'options': opts}
        if kind in CONTAINERS:
            result['children'] = [self.component(child, f'{path}.children[{i}]', depth+1)
                                  for i, child in enumerate(c.children)]
        self.active.remove(id(c))
        return result


def _report_events(ctx, presentation):
    annotations = ctx.config.get('annotations')
    if annotations is False:
        return None
    events = presentation.get('events')
    if annotations is None:
        return events
    if (type(annotations) is not dict or set(annotations) != {'default_visible'}
            or events is None):
        fail('$.events', 'annotation settings require events from the pinned report snapshot',
             'unsupported-content')
    visible = annotations['default_visible']
    if (type(visible) is not list or len(visible) > len(EVENT_TYPES)
            or any(t not in EVENT_TYPES for t in visible)):
        fail('$.events', 'unsupported default_visible event types', 'unsupported-content')
    validate_events(events)
    return [{**event, 'default_visible': event['type'] in visible} for event in events]


def export_preview(ctx: ReportContext, *, presentation=None) -> bytes:
    """Export native report objects as bounded v1 JSON bytes.

    Call from generate(ctx) after adding sections, or with a populated context.
    Export runs on the report-producing side, never on a trusted controller.
    A pinned snapshot presentation can supply native events and metric definitions.
    """
    _check_context(ctx)
    theme = next((name for name, theme in THEMES.items() if ctx.theme is theme), None)
    if theme is None or (ctx.config.get('theme') and ctx.config['theme'] != theme):
        fail('$.theme', 'theme is unsupported in native preview v1', 'unsupported-content')
    if presentation is None:
        presentation = {}
    if type(presentation) is not dict or set(presentation) - {'events', 'metrics'}:
        fail('$', 'malformed pinned report presentation', 'unsupported-content')
    metrics = presentation.get('metrics', {})
    if type(metrics) is not dict or len(metrics) > 100 or any(type(v) is not dict for v in metrics.values()):
        fail('$.metrics', 'malformed pinned metric definitions', 'unsupported-content')
    state = _Exporter(metrics)
    sections = []
    for i, sec in enumerate(ctx.sections):
        if set(sec) != {'title', 'components', 'collapsible', 'default_collapsed'}:
            fail(f'$.sections[{i}]', 'unsupported section fields', 'unsupported-content')
        sections.append({**sec, 'components': [state.component(c, f'$.sections[{i}].components[{j}]')
                                               for j, c in enumerate(sec['components'])]})
    doc = {'version': VERSION, 'title': ctx.config.get('name', 'Report'),
           'subtitle': ctx.header_meta.get('subtitle', ''), 'datasets': state.datasets, 'sections': sections}
    if theme != DEFAULT_THEME_NAME:
        doc['theme'] = theme
    events = _report_events(ctx, presentation)
    if events is not None:
        doc['events'] = events
    doc = validate_preview(doc)
    return json.dumps(doc, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('utf-8')


def reconstruct(doc):
    """Private: doc has just been revalidated. Never discover report code."""
    frames = {}
    for dataset in doc['datasets']:
        columns = dataset['columns']
        # Object dtype preserves null, boolean and integer cell identities.
        frame = pd.DataFrame(dataset['rows'], columns=[c['name'] for c in columns], dtype=object)
        for c in columns:
            if c['type'] == 'number':
                frame[c['name']] = pd.Series(frame[c['name']], dtype='float64')
        frames[dataset['id']] = frame
    def component(value):
        opts = dict(value['options'])
        if 'df' in opts:
            opts['df'] = frames[opts['df']]
        if value['type'] in CONTAINERS:
            opts['children'] = [component(child) for child in value['children']]
        return FACTORIES[value['type']](**opts)
    return [{**sec, 'components': [component(c) for c in sec['components']]} for sec in doc['sections']]
