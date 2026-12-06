"""Validation for the version 1 restricted native preview document.

No renderer configuration is trusted; these checks run before reconstruction.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date

from trellum.validation._private_preview_schema import (  # noqa: F401 -- re-exported symbols
    EVENT_TYPES,
    PREVIEW_THEMES,
    _kpi_card,
    _scatter,
    _treemap,
    _DATA_COMPONENTS,
    _RESERVED,
    CONTAINERS,
    FORMATS,
    MAX_BYTES,
    MAX_CELLS,
    MAX_COMPONENTS,
    MAX_DATASETS,
    MAX_NESTING,
    MAX_NUMBER,
    OPTIONS,
    REQUIRED,
    VERSION,
    PreviewError,
    _bar,
    _column,
    _combo,
    _common_options,
    _comparison_table,
    _doughnut,
    _kpis,
    _line,
    _stacked_bar,
    _table,
    array,
    boolean,
    enum,
    fail,
    iso_date,
    number,
    obj,
    text,
)


PRESENTATION_FILE = "snapshot_presentation.json"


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
        return json.loads(
            raw.decode('utf-8'), object_pairs_hook=_pairs,
            parse_int=integer,
            parse_constant=lambda value: fail('$', f'nonfinite JSON number: {value}'),
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, PreviewError):
            raise
        fail('$', f'invalid JSON: {exc}')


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
            bound_cols, bound_rows = self.sources[ds]
        else:
            bound_cols, bound_rows = cols, rows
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
            self.sources[sid] = (cols, rows)
        validators = {
            'LineChart': _line, 'AreaChart': _line, 'BarChart': _bar,
            'StackedBar': _stacked_bar, 'ComboChart': _combo, 'DoughnutChart': _doughnut,
            'DataTable': _table, 'ComparisonTable': _comparison_table, 'TreemapChart': _treemap,
        }
        if kind in validators:
            validators[kind](opts, cols, bound_cols, p)
        if kind == 'TreemapChart':
            groups = opts['group_cols']
            self.rendered_cells += len(bound_rows) * (len(groups) + 1)
            if self.rendered_cells > MAX_CELLS:
                fail(p+'.df', 'expanded native data exceeds cell budget', 'resource-limit')
            columns = list(bound_cols)
            indexes = [columns.index(group) for group in groups]
            paths = set()
            for row in bound_rows:
                paths.add(tuple(row[i] for i in indexes))
                if len(paths) > 500:
                    fail(p+'.group_cols', 'treemap exceeds 500 hierarchy paths', 'resource-limit')
        if kind == 'ScatterChart':
            _scatter(opts, cols, rows, p)
        if kind == 'KpiCard':
            _kpi_card(opts, p)
        if kind == 'KpiRow':
            _kpis(opts, bound_cols, p)
        if kind == 'FilterBar':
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
            fields = ('type', 'column', 'label')
            slider = type(f) is dict and f.get('type') == 'slider'
            options = ('format', 'default_min', 'default_max') if slider else ('multi', 'default_empty', 'default_days', 'default', 'no_all')
            obj(f, fields + options, fp, ('column',))
            ft = f.get('type', 'dropdown')
            enum(ft, ('dropdown', 'date_range', 'toggle', 'slider'), fp+'.type')
            _column(cols, bound_cols, f['column'], fp+'.column')
            if f['column'] in seen:
                fail(fp, 'duplicate filter column')
            seen.add(f['column'])
            if 'label' in f:
                text(f['label'], fp+'.label')
            if ft in ('dropdown', 'toggle'):
                self._check_choice_filter(ft, f, cols, rows, fp)
            elif ft == 'slider':
                self._check_slider_filter(f, cols, rows, bound_cols, fp)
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
            self._check_propagate(prop, opts['dataset_id'], bound_cols, p)

    def _check_slider_filter(self, spec, cols, rows, bound_cols, path):
        column = spec['column']
        _column(cols, bound_cols, column, path+'.column', True)
        if 'format' in spec:
            enum(spec['format'], ('number', 'currency', 'percent'), path+'.format')
        index = list(cols).index(column)
        values = [row[index] for row in rows if row[index] is not None]
        low, high = min(values, default=0), max(values, default=0)
        if low >= high:
            fail(path, 'numeric slider requires a measured range')
        start, end = spec.get('default_min', low), spec.get('default_max', high)
        number(start, path+'.default_min', low, high)
        number(end, path+'.default_max', start, high)

    def _check_choice_filter(self, ft, f, cols, rows, fp):
        if cols[f['column']] not in ('string', 'date'):
            fail(fp, f'preview {ft} requires a string or date column', 'unsupported-content')
        bad = ('default_days', 'default', 'no_all') if ft == 'dropdown' else ('default_days', 'multi', 'default_empty')
        if any(k in f for k in bad):
            fail(fp, f'unsupported {ft} option')
        if ft == 'dropdown':
            for key in ('multi', 'default_empty'):
                if key in f:
                    boolean(f[key], fp+'.'+key)
            limit = 500
        else:
            if 'no_all' in f:
                boolean(f['no_all'], fp+'.no_all')
            if 'default' in f and f['default'] is not None:
                text(f['default'], fp+'.default')
            limit = 24
        ci = list(cols).index(f['column'])
        choices = {str(r[ci]) for r in rows if r[ci] is not None}
        if len(choices) > limit:
            fail(fp, f'{ft} exceeds {limit} choices', 'resource-limit')
        self.rendered_bytes += len(json.dumps(sorted(choices), ensure_ascii=True).encode())
        if self.rendered_bytes > MAX_BYTES:
            fail(fp, 'expanded filter data exceeds byte budget', 'resource-limit')

    def _check_propagate(self, prop, ds_id, bound_cols, p):
        if type(prop) is not dict or len(prop) > MAX_DATASETS:
            fail(p+'.propagate_to', 'expected mapping of target DataSources')
        for target_ds, col_map in prop.items():
            tp = f'{p}.propagate_to[{target_ds!r}]'
            if type(target_ds) is not str or target_ds not in self.sources or target_ds == ds_id:
                fail(tp, 'propagate_to target must name a different earlier DataSource')
            if type(col_map) is not dict or not 1 <= len(col_map) <= 8:
                fail(tp, 'expected 1..8 column mappings')
            target_cols, _ = self.sources[target_ds]
            for src_col, dst_col in col_map.items():
                text(src_col, tp)
                text(dst_col, tp)
                if src_col not in bound_cols or dst_col not in target_cols:
                    fail(tp, 'propagated columns must exist in source and target DataSources')
                if bound_cols[src_col] != target_cols[dst_col]:
                    fail(tp, 'propagated columns must have matching types')


def validate_events(events):
    for i, ev in enumerate(array(events, '$.events', 100)):
        p = f'$.events[{i}]'
        fields = ('date', 'end_date', 'label', 'type', 'studio', 'default_visible')
        obj(ev, fields, p, ('date', 'label', 'type', 'default_visible'))
        iso_date(ev['date'], p+'.date')
        if ev.get('end_date', '') != '':
            iso_date(ev['end_date'], p+'.end_date')
            if ev['end_date'] < ev['date']:
                fail(p+'.end_date', 'must be at least date')
        text(ev['label'], p+'.label')
        enum(ev['type'], EVENT_TYPES, p+'.type')
        if 'studio' in ev:
            text(ev['studio'], p+'.studio', 100)
        boolean(ev['default_visible'], p+'.default_visible')


def validate_preview(document: bytes | str | dict) -> dict:
    """Validate and return a detached JSON object; this is not an attestation.

    render_preview always repeats validation, including when given this result.
    Trusted controllers must supply provenance independently of these bytes.
    """
    doc = _parse(document)
    obj(doc, ('version', 'title', 'subtitle', 'datasets', 'sections', 'theme', 'events'), '$',
        ('version', 'title', 'subtitle', 'datasets', 'sections'))
    if type(doc['version']) is not int or doc['version'] != VERSION:
        fail('$.version', 'unsupported preview schema version', 'unsupported-version')
    text(doc['title'], '$.title')
    text(doc['subtitle'], '$.subtitle', 2048)
    if 'theme' in doc:
        enum(doc['theme'], PREVIEW_THEMES, '$.theme')
    if 'events' in doc:
        validate_events(doc['events'])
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
