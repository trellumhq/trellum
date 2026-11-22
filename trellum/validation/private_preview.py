"""Validation for the version 1 restricted native preview document.

No renderer configuration is trusted; these checks run before reconstruction.
"""
from __future__ import annotations

import json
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


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            fail('$', f'duplicate JSON key: {key}')
        out[key] = value
    return out


def _encode_object(document):
    """Detach a JSON object without expanding aliases beyond the byte budget."""
    output = bytearray()
    active = set()

    def emit(value):
        if len(output) + len(value) > MAX_BYTES:
            fail('$', f'JSON exceeds {MAX_BYTES} bytes', 'resource-limit')
        output.extend(value)

    def string(value):
        emit(b'"')
        # The encoder sees bounded scalar chunks, never a whole container or
        # an arbitrarily large escaped string. Surrogate checks run on decode.
        for offset in range(0, len(value), 4096):
            emit(json.dumps(value[offset:offset + 4096], ensure_ascii=True)[1:-1].encode('ascii'))
        emit(b'"')

    def visit(value, depth=0):
        kind = type(value)
        if kind in (dict, list):
            if depth >= 40:
                fail('$', 'JSON nesting exceeds 40', 'resource-limit')
            identity = id(value)
            if identity in active:
                fail('$', 'cyclic JSON container')
            active.add(identity)
            emit(b'{' if kind is dict else b'[')
            for index, key in enumerate(value):
                if index:
                    emit(b',')
                if kind is dict:
                    if type(key) is not str:
                        fail('$', 'JSON object keys must be text')
                    string(key)
                    emit(b':')
                    visit(value[key], depth + 1)
                else:
                    visit(key, depth + 1)
            emit(b'}' if kind is dict else b']')
            active.remove(identity)
        elif kind is str:
            string(value)
        elif value is None or kind is bool:
            emit(b'null' if value is None else b'true' if value else b'false')
        elif kind is int:
            if abs(value) > 2**53 - 1:
                fail('$', 'unsafe JSON integer')
            emit(str(value).encode('ascii'))
        elif kind is float and math.isfinite(value):
            emit(json.dumps(value).encode('ascii'))
        else:
            fail('$', 'expected finite JSON values')

    visit(document)
    return bytes(output)


def _parse(raw):
    if type(raw) is dict:
        raw = _encode_object(raw)
    elif type(raw) is str:
        if len(raw) > MAX_BYTES:
            fail('$', f'JSON exceeds {MAX_BYTES} bytes', 'resource-limit')
        try:
            raw = raw.encode('utf-8')
        except UnicodeError:
            fail('$', 'invalid UTF-8')
    if type(raw) is not bytes:
        fail('$', 'expected JSON bytes, text or a JSON object')
    if len(raw) > MAX_BYTES:
        fail('$', f'JSON exceeds {MAX_BYTES} bytes', 'resource-limit')
    # Bound nesting BEFORE the recursive JSON decoder. Count containers only
    # outside quoted strings, including escaped quotes/backslashes correctly.
    depth = 0
    quoted = escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > 40:
                fail('$', 'JSON nesting exceeds 40', 'resource-limit')
        elif byte in (93, 125):
            depth -= 1
    def integer(value):
        if len(value.lstrip('-')) > 16:
            fail('$', 'unsafe JSON integer')
        result = int(value)
        if abs(result) > 2**53 - 1:
            fail('$', 'unsafe JSON integer')
        return result
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs,
                          parse_int=integer,
                          parse_constant=lambda value: fail('$', f'nonfinite JSON number: {value}'))
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, PreviewError):
            raise
        fail('$', f'invalid JSON: {exc}')


# Exact option names. Anything else is rejected, even a familiar native option.
OPTIONS = {
    'DataSource': {'id', 'df'},
    'FilterBar': {'dataset_id', 'df', 'filters', 'propagate_to'},
    'Section': {'title', 'collapsible', 'default_collapsed'},
    'Panel': {'title'},
    'Grid': {'columns', 'card', 'min_width', 'show_titles', 'show_controls', 'color_cycle'},
    'KpiRow': {'kpis', 'dataset_id', 'static', 'mobile_collapse', 'live_context'},
    'LineChart': {'df', 'x', 'y', 'title', 'dataset_id', 'static', 'y_labels', 'colors',
                  'show_legend', 'y_format', 'y_min', 'y_max', 'tension', 'height',
                  'show_labels', 'header_context', 'result_presentation'},
    'BarChart': {'df', 'x', 'y', 'title', 'y_cols', 'y_labels', 'horizontal', 'stacked',
                 'net_color', 'dataset_id', 'static', 'y_format', 'sort', 'y_min', 'y_max',
                 'show_labels', 'top_n', 'top_n_show_other', 'show_values', 'header_context'},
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
                      'center_total', 'center_label', 'value_format', 'precision', 'header_context'},
    'DataTable': {'df', 'title', 'dataset_id', 'static', 'columns', 'max_rows',
                  'sortable', 'searchable', 'live_context'},
    'ComparisonTable': {'df', 'title', 'value_col', 'compare_cols', 'dataset_id', 'static',
                        'columns', 'show_divider', 'row_limit'},
}
REQUIRED = {
    'DataSource': ('id', 'df'), 'FilterBar': ('dataset_id', 'df', 'filters'),
    'Section': ('title',), 'Panel': (), 'Grid': (), 'KpiRow': ('kpis',),
    'LineChart': ('df', 'x', 'y'), 'BarChart': ('df', 'x', 'y', 'title'),
    'StackedBar': ('df', 'x', 'y_cols', 'title'), 'ComboChart': ('df', 'x', 'bar_cols', 'line_cols'),
    'AreaChart': ('df', 'x', 'y'), 'DoughnutChart': ('df', 'label', 'value', 'title'),
    'DataTable': ('df', 'title'), 'ComparisonTable': ('df', 'title', 'value_col', 'compare_cols'),
}
CONTAINERS = ('Section', 'Panel', 'Grid')
_DATA_COMPONENTS = ('LineChart', 'BarChart', 'StackedBar', 'ComboChart', 'AreaChart',
                    'DoughnutChart', 'DataTable', 'ComparisonTable')


def _datasets(datasets):
    frames = {}
    total_cells = 0
    for i, dataset in enumerate(array(datasets, '$.datasets', MAX_DATASETS)):
        p = f'$.datasets[{i}]'
        obj(dataset, ('id', 'columns', 'rows'), p, ('id', 'columns', 'rows'))
        name = dataset['id']
        text(name, p+'.id', 32)
        if not re.fullmatch(r'd[1-9][0-9]*', name) or name in frames:
            fail(p+'.id', 'expected a unique dataset reference d1, d2, ...')
        cols = {}
        for j, col in enumerate(array(dataset['columns'], p+'.columns', 128, 1)):
            cp = f'{p}.columns[{j}]'
            obj(col, ('name', 'type'), cp, ('name', 'type'))
            text(col['name'], cp+'.name', 128)
            if not col['name'] or col['name'] in cols or col['name'] in _RESERVED:
                fail(cp+'.name', 'empty, duplicate or reserved native column name')
            enum(col['type'], ('string', 'number', 'boolean', 'date'), cp+'.type')
            cols[col['name']] = col['type']
        rows = array(dataset['rows'], p+'.rows', MAX_CELLS)
        total_cells += len(rows) * len(cols)
        if total_cells > MAX_CELLS:
            fail(p+'.rows', f'total cells exceed {MAX_CELLS}', 'resource-limit')
        for ri, row in enumerate(rows):
            rp = f'{p}.rows[{ri}]'
            array(row, rp, len(cols), len(cols))
            for ci, (value, typ) in enumerate(zip(row, cols.values())):
                vp = f'{rp}[{ci}]'
                if value is None:
                    continue
                if typ == 'number':
                    number(value, vp)
                elif typ == 'boolean':
                    boolean(value, vp)
                elif typ == 'date':
                    iso_date(value, vp)
                else:
                    text(value, vp, 4096)
        frames[name] = (cols, rows)
    return frames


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
                     'center_total', 'show_divider'):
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
            number(v, q, 0, 12, True)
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
        elif key in ('y_format', 'value_format', 'bar_format', 'line_format') and v is not None:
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
    ys = opts['y'] if type(opts['y']) is list else [opts['y']]
    for y in array(ys, p+'.y', 8, 1):
        _column(cols, bound_cols, y, p+'.y', True)
    if opts.get('y_labels') is not None and len(opts['y_labels']) != len(ys):
        fail(p+'.y_labels', 'one label required for each y column')
    if opts.get('y_min') is not None and opts.get('y_max') is not None and opts['y_min'] > opts['y_max']:
        fail(p+'.y_max', 'must be at least y_min')


def _bar(opts, cols, bound_cols, p):
    _column(cols, bound_cols, opts['x'], p+'.x')
    ys = opts.get('y_cols') if opts.get('y_cols') is not None else [opts['y']]
    if opts.get('y_cols') is None:
        _column(cols, bound_cols, opts['y'], p+'.y', True)
    else:
        for y in array(ys, p+'.y_cols', 8, 1):
            _column(cols, bound_cols, y, p+'.y_cols', True)
    if opts.get('y_labels') is not None and len(opts['y_labels']) != len(ys):
        fail(p+'.y_labels', 'one label required for each y column')
    if opts.get('y_min') is not None and opts.get('y_max') is not None and opts['y_min'] > opts['y_max']:
        fail(p+'.y_max', 'must be at least y_min')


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


def _kpis(opts, bound_cols, p):
    for i, k in enumerate(array(opts['kpis'], p+'.kpis', 12, 1)):
        kp = f'{p}.kpis[{i}]'
        obj(k, ('label', 'format', 'value', 'agg', 'column', 'numerator', 'denominator',
                'alignment', 'full_number', 'precision', 'sub'), kp, ('label',))
        text(k['label'], kp+'.label')
        if 'format' in k:
            enum(k['format'], FORMATS, kp+'.format')
        if 'alignment' in k:
            enum(k['alignment'], ('left', 'center'), kp+'.alignment')
        if 'full_number' in k:
            boolean(k['full_number'], kp+'.full_number')
        if k.get('precision') is not None:
            number(k['precision'], kp+'.precision', 0, 6, True)
        if k.get('sub') is not None:
            text(k['sub'], kp+'.sub')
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


class _TreeValidator:
    def __init__(self, frames):
        self.frames = frames
        self.sources = {}
        self.count = self.rendered_cells = self.rendered_bytes = 0

    def frame(self, ref, path):
        if type(ref) is not str or ref not in self.frames:
            fail(path, 'unknown typed dataset reference')
        return self.frames[ref]

    def node(self, value, path, depth):
        self.count += 1
        if self.count > MAX_COMPONENTS or depth > MAX_NESTING:
            fail(path, 'component count or nesting limit exceeded', 'resource-limit')
        obj(value, ('type', 'options', 'children'), path, ('type', 'options'))
        kind = value['type']
        enum(kind, tuple(OPTIONS), path+'.type')
        opts = obj(value['options'], OPTIONS[kind], path+'.options', REQUIRED[kind])
        p = path+'.options'
        cols, rows = self.frame(opts['df'], p+'.df') if 'df' in opts else ({}, [])
        ds = opts.get('dataset_id')
        if ds is not None:
            if type(ds) is not str or ds not in self.sources:
                fail(p+'.dataset_id', 'reference must name an earlier DataSource')
            bound_cols = self.sources[ds]
        else:
            bound_cols = cols
        if kind == 'DataSource' or (kind in _DATA_COMPONENTS and ds is None):
            self.rendered_cells += len(cols) * len(rows)
            self.rendered_bytes += len(json.dumps(rows, ensure_ascii=True).encode())
            if self.rendered_cells > MAX_CELLS or self.rendered_bytes > MAX_BYTES:
                fail(p+'.df', 'expanded native data exceeds cell/byte budget', 'resource-limit')
        _common_options(kind, opts, p)
        if kind == 'DataSource':
            sid = opts['id']
            text(sid, p+'.id', 32)
            if not re.fullmatch(r's[1-9][0-9]*', sid) or sid in self.sources:
                fail(p+'.id', 'expected a unique source reference s1, s2, ...')
            self.sources[sid] = cols
        if kind in ("LineChart", "AreaChart"):
            _line(opts, cols, bound_cols, p)
        if kind == "BarChart":
            _bar(opts, cols, bound_cols, p)
        if kind == "StackedBar":
            _stacked_bar(opts, cols, bound_cols, p)
        if kind == "ComboChart":
            _combo(opts, cols, bound_cols, p)
        if kind == "DoughnutChart":
            _doughnut(opts, cols, bound_cols, p)
        if kind == "DataTable":
            _table(opts, cols, bound_cols, p)
        if kind == "ComparisonTable":
            _comparison_table(opts, cols, bound_cols, p)
        if kind == "KpiRow":
            _kpis(opts, bound_cols, p)
        if kind == "FilterBar":
            self.filters(opts, cols, rows, bound_cols, p)
        if kind in CONTAINERS:
            if 'children' not in value:
                fail(path, 'container requires children')
            for i, child in enumerate(array(value['children'], path+'.children', 100)):
                self.node(child, f'{path}.children[{i}]', depth+1)
        elif 'children' in value:
            fail(path+'.children', 'component does not accept children')

    def filters(self, opts, cols, rows, bound_cols, p):
        if opts.get('dataset_id') is None:
            fail(p+'.dataset_id', 'FilterBar requires a DataSource')
        seen = set()
        for i, f in enumerate(array(opts['filters'], p+'.filters', 8, 1)):
            fp = f'{p}.filters[{i}]'
            obj(f, ('type', 'column', 'label', 'multi', 'default_empty', 'default_days', 'default', 'no_all'), fp, ('column',))
            ft = f.get('type', 'dropdown')
            enum(ft, ('dropdown', 'date_range', 'toggle'), fp+'.type')
            _column(cols, bound_cols, f['column'], fp+'.column')
            if f['column'] in seen:
                fail(fp, 'duplicate filter column')
            seen.add(f['column'])
            if 'label' in f:
                text(f['label'], fp+'.label')
            if ft == 'dropdown':
                if cols[f['column']] not in ('string', 'date'):
                    fail(fp, 'preview dropdown requires a string or date column', 'unsupported-content')
                if any(k in f for k in ('default_days', 'default', 'no_all')):
                    fail(fp, 'unsupported dropdown option')
                for key in ('multi', 'default_empty'):
                    if key in f:
                        boolean(f[key], fp+'.'+key)
                ci = list(cols).index(f['column'])
                choices = {str(r[ci]) for r in rows if r[ci] is not None}
                if len(choices) > 500:
                    fail(fp, 'dropdown exceeds 500 choices', 'resource-limit')
                self.rendered_bytes += len(json.dumps(sorted(choices), ensure_ascii=True).encode())
                if self.rendered_bytes > MAX_BYTES:
                    fail(fp, 'expanded filter data exceeds byte budget', 'resource-limit')
            elif ft == 'toggle':
                if cols[f['column']] not in ('string', 'date'):
                    fail(fp, 'preview toggle requires a string or date column', 'unsupported-content')
                if any(k in f for k in ('default_days', 'multi', 'default_empty')):
                    fail(fp, 'unsupported toggle option')
                if 'no_all' in f:
                    boolean(f['no_all'], fp+'.no_all')
                if 'default' in f and f['default'] is not None:
                    text(f['default'], fp+'.default')
                ci = list(cols).index(f['column'])
                choices = {str(r[ci]) for r in rows if r[ci] is not None}
                if len(choices) > 24:
                    fail(fp, 'toggle exceeds 24 choices', 'resource-limit')
                self.rendered_bytes += len(json.dumps(sorted(choices), ensure_ascii=True).encode())
                if self.rendered_bytes > MAX_BYTES:
                    fail(fp, 'expanded filter data exceeds byte budget', 'resource-limit')
            else:
                if cols[f['column']] != 'date' or bound_cols[f['column']] != 'date':
                    fail(fp, 'date_range requires a typed date column')
                if any(k in f for k in ('multi', 'default_empty', 'default', 'no_all')):
                    fail(fp, 'unsupported date_range option')
                if 'default_days' in f:
                    number(f['default_days'], fp+'.default_days', 1, 36600, True)
                    ci = list(cols).index(f['column'])
                    dates = [r[ci] for r in rows if r[ci] is not None]
                    if dates and date.fromisoformat(max(dates)).toordinal() <= f['default_days']:
                        fail(fp+'.default_days', 'date range would precede year 1')
        prop = opts.get('propagate_to')
        if prop is not None:
            if type(prop) is not dict or len(prop) > MAX_DATASETS:
                fail(p+'.propagate_to', 'expected mapping of target DataSources')
            for target_ds, col_map in prop.items():
                tp = f'{p}.propagate_to[{target_ds!r}]'
                if type(target_ds) is not str or target_ds not in self.sources or target_ds == opts['dataset_id']:
                    fail(tp, 'propagate_to target must name a different earlier DataSource')
                if type(col_map) is not dict or not 1 <= len(col_map) <= 8:
                    fail(tp, 'expected 1..8 column mappings')
                target_cols = self.sources[target_ds]
                for src_col, dst_col in col_map.items():
                    text(src_col, tp)
                    text(dst_col, tp)
                    if src_col not in bound_cols or dst_col not in target_cols:
                        fail(tp, 'propagated columns must exist in source and target DataSources')
                    if bound_cols[src_col] != target_cols[dst_col]:
                        fail(tp, 'propagated columns must have matching types')


def validate_preview(document: bytes | str | dict) -> dict:
    """Validate and return a detached JSON object; this is not an attestation.

    render_preview always repeats validation, including when given this result.
    Trusted controllers must supply provenance independently of these bytes.
    """
    doc = _parse(document)
    obj(doc, ('version', 'title', 'subtitle', 'datasets', 'sections'), '$',
        ('version', 'title', 'subtitle', 'datasets', 'sections'))
    if type(doc['version']) is not int or doc['version'] != VERSION:
        fail('$.version', 'unsupported preview schema version', 'unsupported-version')
    text(doc['title'], '$.title')
    text(doc['subtitle'], '$.subtitle', 2048)
    state = _TreeValidator(_datasets(doc["datasets"]))
    for i, section in enumerate(array(doc['sections'], '$.sections', 100)):
        p = f'$.sections[{i}]'
        obj(section, ('title', 'components', 'collapsible', 'default_collapsed'), p,
            ('title', 'components', 'collapsible', 'default_collapsed'))
        text(section['title'], p+'.title')
        boolean(section['collapsible'], p+'.collapsible')
        boolean(section['default_collapsed'], p+'.default_collapsed')
        for j, component in enumerate(array(section['components'], p+'.components', 100)):
            state.node(component, f'{p}.components[{j}]', 1)
    return doc


def validate_build_config(config):
    """Reject nonordinary/disabled content before explicit source discovery."""
    if not isinstance(config, dict) or config.get('kind', 'report') != 'report' or config.get('disabled'):
        fail('$', 'native build requires an enabled ordinary report', 'unsupported-content')
