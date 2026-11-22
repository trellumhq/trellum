"""Strict data-only v1 analysis documents; no project or host access."""

import json
import math
from decimal import Decimal, DecimalException

MAX_BYTES = 65536
MAX_TABLES = 4
MAX_ROWS = 200
MAX_COLUMNS = 32
MAX_CELLS = 4096
MAX_STRING = 2048
MAX_LABEL = 128
MAX_NOTES = 4
MAX_DEPTH = 5
MAX_INTEGER = 2**53 - 1


class AnalysisResultError(ValueError):
    """Invalid data or an explicit limit failure; no partial export is returned."""


def require(condition):
    if not condition:
        raise AnalysisResultError('Invalid analysis result or analysis result limit exceeded.')


def text(value, limit):
    require(type(value) is str and len(value) <= limit)
    try:
        require(len(value.encode('utf-8')) <= limit)
    except UnicodeError:
        raise AnalysisResultError('Invalid analysis result text.') from None
    return value


def scalar(value):
    if value is None or type(value) is bool:
        return value
    if type(value) is int:
        require(abs(value) <= MAX_INTEGER)
    elif type(value) is float:
        require(math.isfinite(value))
    elif type(value) is str:
        text(value, MAX_STRING)
    else:
        require(False)
    return value


def normalize(value):
    """Validate plain builtins and return an independent, bounded document."""
    require(
        type(value) is dict
        and {'version', 'kind', 'tables'} <= value.keys()
        and value.keys() <= {'version', 'kind', 'tables', 'notes'}
    )
    require(
        type(value['version']) is int
        and value['version'] == 1
        and type(value['kind']) is str
        and value['kind'] == 'analysis_result'
    )
    tables = value['tables']
    require(type(tables) is list and 1 <= len(tables) <= MAX_TABLES)
    result, cells = [], 0
    for table in tables:
        require(type(table) is dict and set(table) == {'label', 'columns', 'rows'})
        label = text(table['label'], MAX_LABEL)
        columns, rows = table['columns'], table['rows']
        require(type(columns) is list and 1 <= len(columns) <= MAX_COLUMNS)
        columns = [text(c, MAX_LABEL) for c in columns]
        require(all(columns) and len(set(columns)) == len(columns))
        require(type(rows) is list and len(rows) <= MAX_ROWS)
        cells += len(rows) * len(columns)
        require(cells <= MAX_CELLS)
        output = []
        for row in rows:
            require(type(row) is list and len(row) == len(columns))
            output.append([scalar(cell) for cell in row])
        result.append({'label': label, 'columns': columns, 'rows': output})
    normalized = {'version': 1, 'kind': 'analysis_result', 'tables': result}
    if 'notes' in value:
        require(type(value['notes']) is list and len(value['notes']) <= MAX_NOTES)
        normalized['notes'] = [text(n, MAX_STRING) for n in value['notes']]
    return normalized


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def _float(token):
    value = float(token)
    require(math.isfinite(value) and Decimal(str(value)) == Decimal(token))
    return value


def validate_analysis_result(payload):
    """Decode at most 64 KiB UTF-8 JSON, rejecting ambiguous/lossy data."""
    require(type(payload) is bytes and 0 < len(payload) <= MAX_BYTES)
    try:
        source = payload.decode('utf-8')
        # Check nesting before the JSON decoder constructs any containers.
        depth, quoted, escaped = 0, False, False
        for char in source:
            if quoted:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in '[{':
                depth += 1
                require(depth <= MAX_DEPTH)
            elif char in ']}':
                depth -= 1
        value = json.loads(
            source,
            object_pairs_hook=_pairs,
            parse_float=_float,
            parse_constant=lambda _: require(False),
        )
        return normalize(value)
    except (UnicodeError, ValueError, OverflowError, RecursionError, DecimalException):
        raise AnalysisResultError(
            'Invalid analysis result or analysis result limit exceeded.'
        ) from None
