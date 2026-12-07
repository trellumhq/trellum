"""Component schemas and option validators for version 1 native preview documents."""
from __future__ import annotations

import math
import re
from datetime import date

VERSION = 1
MAX_BYTES = 8 * 1024 * 1024
MAX_DATASETS = 8
MAX_CELLS = 250_000
MAX_COMPONENTS = 100
MAX_NESTING = 8
MAX_NUMBER = 1_000_000_000
PREVIEW_THEMES = ('trellum dark', 'ocean')
EVENT_TYPES = ('campaign', 'ab_test', 'release', 'incident', 'event', 'power_bet')
FORMATS = ('number', 'currency', 'chips', 'percent', 'ratio', 'plain')
# Native JavaScript consumers also use object properties to address columns.
_RESERVED = {'__proto__', 'prototype', 'constructor', 'toString', 'valueOf',
             'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable',
             'toLocaleString', '__defineGetter__', '__defineSetter__',
             '__lookupGetter__', '__lookupSetter__'}


class PreviewError(ValueError):
    """An unsupported or malformed preview, with a stable code and field path."""

    def __init__(self, path, message, code='invalid-preview'):
        self.path, self.code = path, code
        super().__init__(f'{path}: {message}')


def fail(path, message, code='invalid-preview'):
    raise PreviewError(path, message, code)


def obj(value, keys, path, required=()):
    if type(value) is not dict:
        fail(path, 'expected an object')
    unknown = set(value) - set(keys)
    if unknown:
        fail(path, f'unsupported fields: {", ".join(sorted(unknown))}', 'unsupported-content')
    missing = set(required) - set(value)
    if missing:
        fail(path, f'missing fields: {", ".join(sorted(missing))}')
    return value


def array(value, path, maximum=100, minimum=0):
    if type(value) is not list or not minimum <= len(value) <= maximum:
        fail(path, f'expected an array of {minimum}..{maximum} items')
    return value


def text(value, path, maximum=512):
    if type(value) is not str or len(value) > maximum:
        fail(path, f'expected text of at most {maximum} characters')
    if any(ord(c) < 32 and c not in '\n\r\t' or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        fail(path, 'invalid text character')
    return value


def boolean(value, path):
    if type(value) is not bool:
        fail(path, 'expected boolean')


def number(value, path, low=-MAX_NUMBER, high=MAX_NUMBER, integer=False):
    if (type(value) not in ((int,) if integer else (int, float))
            or not math.isfinite(value) or not low <= value <= high):
        fail(path, f'expected {"integer" if integer else "finite number"} in {low}..{high}')


def enum(value, choices, path):
    if type(value) is not str or value not in choices:
        fail(path, f'expected one of {", ".join(choices)}')


def iso_date(value, path):
    text(value, path, 10)
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError()
        date.fromisoformat(value)
    except ValueError:
        fail(path, 'expected an ISO calendar date YYYY-MM-DD')


# Exact option names. Anything else is rejected, even a familiar native option.
OPTIONS = {
    'DataSource': {'id', 'df'},
    'FilterBar': {'dataset_id', 'df', 'filters', 'propagate_to'},
    'Section': {'title', 'collapsible', 'default_collapsed'},
    'Panel': {'title'},
    'Grid': {'columns', 'card', 'min_width', 'show_titles', 'show_controls', 'color_cycle'},
    'KpiCard': {'label', 'value', 'format', 'delta', 'delta_direction', 'sub',
                'alignment', 'full_number', 'precision'},
    'KpiRow': {'kpis', 'dataset_id', 'static', 'mobile_collapse', 'live_context'},
    'LineChart': {'df', 'x', 'y', 'title', 'dataset_id', 'static', 'y_labels', 'colors',
                  'show_legend', 'y_format', 'y_min', 'y_max', 'tension', 'height',
                  'show_labels', 'header_context', 'result_presentation', 'ratios'},
    'BarChart': {'df', 'x', 'y', 'title', 'y_cols', 'y_labels', 'horizontal', 'stacked',
                 'net_color', 'dataset_id', 'static', 'y_format', 'sort', 'y_min', 'y_max',
                 'show_labels', 'top_n', 'top_n_show_other', 'show_values', 'header_context', 'ratios'},
    'StackedBar': {'df', 'x', 'y_cols', 'title', 'diverging', 'stack_tooltip_breakdown',
                   'value_format', 'dataset_id', 'static', 'stack_by', 'stack_by_options',
                   'line_cols', 'line_labels', 'normalize_toggle', 'stack_sort', 'max_stacks',
                   'show_legend', 'show_controls', 'height', 'show_totals', 'show_percentages',
                   'header_context'},
    'ComboChart': {'df', 'x', 'bar_cols', 'line_cols', 'title', 'bar_labels', 'line_labels',
                   'bar_format', 'line_format', 'stacked_bars', 'dataset_id', 'static',
                   'line_colors', 'show_labels', 'height', 'y_max', 'y1_max',
                   'left_axis_label', 'right_axis_label', 'header_context'},
    'AreaChart': {'df', 'x', 'y', 'title', 'y_labels', 'stacked', 'dataset_id', 'static',
                  'y_format', 'show_labels', 'header_context'},
    'DoughnutChart': {'df', 'label', 'value', 'title', 'dataset_id', 'static', 'show_labels',
                      'center_total', 'center_label', 'value_format', 'precision', 'header_context',
                      'cross_filter'},
    'TreemapChart': {'df', 'group_cols', 'value', 'title', 'value_format', 'dataset_id',
                     'header_context', 'static'},
    'ScatterChart': {'df', 'x', 'y', 'size', 'title', 'x_format', 'y_format', 'static',
                     'header_context'},
    'DataTable': {'df', 'title', 'dataset_id', 'static', 'columns', 'max_rows',
                  'sortable', 'searchable', 'live_context'},
    'ComparisonTable': {'df', 'title', 'value_col', 'compare_cols', 'dataset_id', 'static',
                        'columns', 'show_divider', 'row_limit', 'conditional_formats'},
}
REQUIRED = {
    'DataSource': ('id', 'df'), 'FilterBar': ('dataset_id', 'df', 'filters'),
    'Section': ('title',), 'Panel': (), 'Grid': (), 'KpiRow': ('kpis',),
    'LineChart': ('df', 'x', 'y'), 'BarChart': ('df', 'x', 'y', 'title'),
    'StackedBar': ('df', 'x', 'y_cols', 'title'), 'ComboChart': ('df', 'x', 'bar_cols', 'line_cols'),
    'AreaChart': ('df', 'x', 'y'), 'DoughnutChart': ('df', 'label', 'value', 'title'),
    'KpiCard': ('label', 'value'),
    'TreemapChart': ('df', 'group_cols', 'value', 'dataset_id'),
    'ScatterChart': ('df', 'x', 'y'),
    'DataTable': ('df', 'title'), 'ComparisonTable': ('df', 'title', 'value_col', 'compare_cols'),
}
CONTAINERS = ('Section', 'Panel', 'Grid')
_DATA_COMPONENTS = ('LineChart', 'BarChart', 'StackedBar', 'ComboChart', 'AreaChart',
                    'DoughnutChart', 'TreemapChart', 'ScatterChart', 'DataTable', 'ComparisonTable')


def _column(cols, bound_cols, c, cp, numeric=False):
    text(c, cp, 128)
    if c not in cols or c not in bound_cols:
        fail(cp, 'column must exist in the actual frame and bound DataSource')
    if cols[c] != bound_cols[c]:
        fail(cp, 'column types must agree between the actual frame and bound DataSource')
    if numeric and (cols[c] != 'number' or bound_cols[c] != 'number'):
        fail(cp, 'aggregation requires a numeric column')


def _common_options(kind, opts, p):
    for key, v in opts.items():
        q = p+'.'+key
        if key in ('title', 'header_context'):
            if v is not None or (key == 'title' and kind != 'Panel'):
                text(v, q, 2048)
        elif key in ('center_label', 'left_axis_label', 'right_axis_label'):
            if v is not None:
                val = text(v, q, 256)
                if key != 'center_label' and not val.strip():
                    fail(q, 'axis label must be non-empty text')
        elif key in ('static', 'collapsible', 'default_collapsed', 'card', 'show_titles',
                     'show_controls', 'show_legend', 'show_labels', 'sortable',
                     'live_context', 'result_presentation', 'horizontal', 'stacked',
                     'net_color', 'top_n_show_other', 'diverging', 'stack_tooltip_breakdown',
                     'normalize_toggle', 'show_totals', 'show_percentages', 'stacked_bars',
                     'center_total', 'show_divider', 'cross_filter', 'full_number'):
            boolean(v, q)
        elif key in ('searchable', 'show_values'):
            if v is not None:
                boolean(v, q)
        elif key == 'columns' and kind == 'Grid':
            number(v, q, 1, 4, True)
        elif key == 'min_width':
            number(v, q, 0, 1200, True)
        elif key == 'color_cycle' and v is not None:
            enum(v, ('theme',), q)
        elif key == 'mobile_collapse':
            number(v, q, 0, 12, True)
        elif key == 'max_rows':
            number(v, q, 1, 1000, True)
        elif key == 'top_n' and v is not None:
            number(v, q, 1, 100, True)
        elif key == 'max_stacks' and v is not None:
            number(v, q, 1, 50, True)
        elif key == 'precision' and v is not None:
            number(v, q, 0, 6 if kind == 'KpiCard' else 12, True)
        elif key == 'sort' and v is not None:
            enum(v, ('asc', 'desc'), q)
        elif key == 'stack_sort' and v is not None:
            enum(v, ('volume_desc', 'volume_asc', 'label_asc', 'label_desc'), q)
        elif key == 'row_limit' and v is not None:
            if v != 'all' and (type(v) is not int or v not in (10, 20, 50, 100)):
                fail(q, 'row_limit must be 10, 20, 50, 100 or "all"')
        elif key == 'height':
            if kind == 'LineChart':
                enum(v, ('compact', 'balanced', 'roomy'), q)
            elif v is not None:
                number(v, q, 128, 1200, True)
        elif key == 'tension':
            number(v, q, 0, 1)
        elif key in ('y_min', 'y_max', 'y1_max') and v is not None:
            number(v, q)
        elif key in ('format', 'x_format', 'y_format', 'value_format', 'bar_format', 'line_format') and v is not None:
            enum(v, FORMATS, q)
        elif key in ('colors', 'line_colors') and v is not None:
            for color in array(v, q, 8, 1):
                if type(color) is not str or not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
                    fail(q, 'colors require six-digit hex #RRGGBB')
        elif key in ('y_labels', 'bar_labels', 'line_labels') and v is not None:
            for label in array(v, q, 8, 1):
                text(label, q)


def _line(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['x'], p+'.x')
    if opts.get('ratios') is not None:
        if opts.get('dataset_id') is None or opts['y'] != '' or opts.get('y_labels') is not None:
            fail(p+'.ratios', 'line ratios require a bound chart with no separate y columns or labels')
        ys = _ratios(opts['ratios'], cols, bound_cols, p+'.ratios')
    else:
        ys = opts['y'] if type(opts['y']) is list else [opts['y']]
        for y in array(ys, p+'.y', 8, 1):
            _column(cols, bound_cols, y, p+'.y', True)
    if opts.get('y_labels') is not None and len(opts['y_labels']) != len(ys):
        fail(p+'.y_labels', 'one label required for each y column')
    if opts.get('y_min') is not None and opts.get('y_max') is not None and opts['y_min'] > opts['y_max']:
        fail(p+'.y_max', 'must be at least y_min')


def _bar(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['x'], p+'.x')
    ys = opts.get('y_cols')
    if ys is None and opts.get('ratios') is not None and opts['y'] == '':
        ys = []
    elif ys is None:
        ys = [opts['y']]
        _column(cols, bound_cols, opts['y'], p+'.y', True)
    else:
        for y in array(ys, p+'.y_cols', 8, 1):
            _column(cols, bound_cols, y, p+'.y_cols', True)
    if opts.get('y_labels') is not None and len(opts['y_labels']) != len(ys):
        fail(p+'.y_labels', 'one label required for each y column')
    if opts.get('y_min') is not None and opts.get('y_max') is not None and opts['y_min'] > opts['y_max']:
        fail(p+'.y_max', 'must be at least y_min')
    if opts.get('ratios') is not None:
        rp = p+'.ratios'
        if opts.get('dataset_id') is None or opts.get('net_color') or opts.get('stacked') or len(set(ys)) != len(ys):
            fail(rp, 'ratios require a bound, unstacked chart with distinct value columns')
        _ratios(opts['ratios'], cols, bound_cols, rp)


def _ratios(ratios, cols, bound_cols, path):
    labels = set()
    for i, ratio in enumerate(array(ratios, path, 8, 1)):
        p = f'{path}[{i}]'
        fields = ('numerator', 'denominator', 'label')
        obj(ratio, fields, p, fields)
        for key in ('numerator', 'denominator'):
            _column(cols, bound_cols, ratio[key], p+'.'+key, True)
        label = text(ratio['label'], p+'.label')
        if not label.strip() or label in labels:
            fail(p+'.label', 'ratio label must be non-empty and unique')
        labels.add(label)
    return labels

def _stacked_bar(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['x'], p+'.x')
    for y in array(opts['y_cols'], p+'.y_cols', 8, 1):
        _column(cols, bound_cols, y, p+'.y_cols', True)
    if opts.get('stack_by') is not None:
        _column(cols, bound_cols, opts['stack_by'], p+'.stack_by')
        if cols[opts['stack_by']] not in ('string', 'date'):
            fail(p+'.stack_by', 'stack_by requires a string or date column')
    if opts.get('stack_by_options') is not None:
        sopts = opts['stack_by_options']
        if type(sopts) is not dict or not 1 <= len(sopts) <= 8:
            fail(p+'.stack_by_options', 'expected 1..8 stack_by options')
        for label, col in sopts.items():
            text(label, p+'.stack_by_options')
            _column(cols, bound_cols, col, p+'.stack_by_options')
            if cols[col] not in ('string', 'date'):
                fail(p+'.stack_by_options', 'stack_by_options require string or date columns')
    if opts.get('line_cols') is not None:
        lcols = array(opts['line_cols'], p+'.line_cols', 4, 1)
        for lc in lcols:
            _column(cols, bound_cols, lc, p+'.line_cols', True)
        if opts.get('line_labels') is not None and len(opts['line_labels']) != len(lcols):
            fail(p+'.line_labels', 'one label required for each line column')
    elif opts.get('line_labels') is not None:
        fail(p+'.line_labels', 'line_labels require line_cols')


def _combo(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['x'], p+'.x')
    bcols = array(opts['bar_cols'], p+'.bar_cols', 8, 1)
    for bc in bcols:
        _column(cols, bound_cols, bc, p+'.bar_cols', True)
    lcols = array(opts['line_cols'], p+'.line_cols', 4, 1)
    for lc in lcols:
        _column(cols, bound_cols, lc, p+'.line_cols', True)
    if opts.get('bar_labels') is not None and len(opts['bar_labels']) != len(bcols):
        fail(p+'.bar_labels', 'one label required for each bar column')
    if opts.get('line_labels') is not None and len(opts['line_labels']) != len(lcols):
        fail(p+'.line_labels', 'one label required for each line column')


def _doughnut(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['label'], p+'.label')
    _column(cols, bound_cols, opts['value'], p+'.value', True)
    if opts.get('cross_filter') and (opts.get('dataset_id') is None or cols[opts['label']] not in ('string', 'date')):
        fail(p+'.cross_filter', 'cross filtering requires a bound string or date column')


def _treemap(opts, cols, bound_cols, p):
    if opts['dataset_id'] is None:
        fail(p+'.dataset_id', 'treemap requires a bound DataSource')
    _column(cols, bound_cols, opts['value'], p+'.value', True)
    groups = array(opts['group_cols'], p+'.group_cols', 2, 1)
    for group in groups:
        _column(cols, bound_cols, group, p+'.group_cols')
        if cols[group] not in ('string', 'date') or group in ('_color', '_value', '_idx', 'children', 'label', 'path'):
            fail(p+'.group_cols', 'expected a string or date hierarchy column')
    if len(set(groups)) != len(groups):
        fail(p+'.group_cols', 'hierarchy columns must be distinct')


def _scatter(opts, cols, rows, p):
    if len(rows) > 1000:
        fail(p+'.df', 'scatter exceeds 1000 points', 'resource-limit')
    for axis in ('x', 'y'):
        _column(cols, cols, opts[axis], p+'.'+axis, True)
    if opts.get('size') is not None:
        _column(cols, cols, opts['size'], p+'.size', True)
        index = list(cols).index(opts['size'])
        if any(row[index] is not None and row[index] < 0 for row in rows):
            fail(p+'.size', 'bubble sizes must be nonnegative')


def _table(opts, cols, bound_cols, p):
    selected = list(cols) if opts.get('columns') is None else opts['columns']
    selected = array(selected, p+'.columns', 128, 1)
    for c in selected:
        _column(cols, bound_cols, c, p+'.columns')
    if len(set(selected)) != len(selected):
        fail(p+'.columns', 'duplicate display columns')


def _comparison_table(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['value_col'], p+'.value_col', True)
    for cc in array(opts['compare_cols'], p+'.compare_cols', 8, 1):
        _column(cols, bound_cols, cc, p+'.compare_cols', True)
    _table(opts, cols, bound_cols, p)
    rules_by_column = opts.get('conditional_formats')
    if rules_by_column is None:
        return
    q = p+'.conditional_formats'
    if type(rules_by_column) is not dict or len(rules_by_column) > 16:
        fail(q, 'expected at most 16 numeric columns with formatting rules')
    for column, rules in rules_by_column.items():
        _column(cols, bound_cols, column, q, True)
        for i, rule in enumerate(array(rules, q, 8, 1)):
            path = f'{q}[{column!r}][{i}]'
            fields = ('op', 'value', 'color')
            obj(rule, fields, path, fields)
            enum(rule['op'], ('>', '<', '>=', '<=', '==', '!='), path+'.op')
            number(rule['value'], path+'.value')
            color = text(rule['color'], path+'.color', 32)
            if color not in ('var(--accent-red)', 'var(--accent-green)') and not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
                fail(path+'.color', 'expected a six-digit hex or supported theme accent')


def _kpi_card(opts, path):
    text(opts['label'], path+'.label')
    if opts['value'] is not None:
        number(opts['value'], path+'.value')
    _kpi_presentation(opts, path)
    if opts.get('delta') is not None:
        text(opts['delta'], path+'.delta')
    if opts.get('delta_direction') is not None:
        enum(opts['delta_direction'], ('up', 'down'), path+'.delta_direction')


def _kpi_presentation(opts, path):
    if 'alignment' in opts:
        enum(opts['alignment'], ('left', 'center'), path+'.alignment')
    if 'full_number' in opts:
        boolean(opts['full_number'], path+'.full_number')
    if opts.get('precision') is not None:
        number(opts['precision'], path+'.precision', 0, 6, True)
    if opts.get('sub') is not None:
        text(opts['sub'], path+'.sub')


def _kpis(opts, bound_cols, p):
    for i, k in enumerate(array(opts['kpis'], p+'.kpis', 12, 1)):
        kp = f'{p}.kpis[{i}]'
        obj(k, ('label', 'format', 'value', 'agg', 'column', 'numerator', 'denominator',
                'alignment', 'full_number', 'precision', 'sub', 'metric'), kp, ('label',))
        text(k['label'], kp+'.label')
        if 'format' in k:
            enum(k['format'], FORMATS, kp+'.format')
        _kpi_presentation(k, kp)
        if 'metric' in k:
            metric = text(k['metric'], kp+'.metric', 128)
            if opts.get('dataset_id') is None or not re.fullmatch(r'[a-z][a-z0-9_]*', metric):
                fail(kp+'.metric', 'metric identity requires a bound KPI and a metric name')
        if 'value' in k:
            if set(k) & {'agg', 'column', 'numerator', 'denominator'}:
                fail(kp, 'value cannot be combined with aggregation')
            if k['value'] is not None:
                number(k['value'], kp+'.value')
        else:
            if opts.get('dataset_id') is None:
                fail(kp, 'aggregation requires dataset_id')
            agg = k.get('agg', 'sum')
            enum(agg, ('sum', 'abssum', 'count', 'ratio'), kp+'.agg')
            required = ('numerator', 'denominator') if agg == 'ratio' else (() if agg == 'count' else ('column',))
            if set(k) & ({'column', 'numerator', 'denominator'} - set(required)):
                fail(kp, 'unsupported columns for this aggregation')
            for c in required:
                if type(k.get(c)) is not str or bound_cols.get(k[c]) != 'number':
                    fail(kp+'.'+c, 'requires a numeric column in the DataSource')
