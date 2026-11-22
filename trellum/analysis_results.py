"""Standalone bounded ad hoc data export, independent of report authoring."""

import json

from .validation.analysis_result import (
    MAX_BYTES,
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_ROWS,
    AnalysisResultError,
    normalize,
    require,
    validate_analysis_result,
)

__all__ = [
    'AnalysisResultError',
    'export_analysis_result',
    'dataframe_table',
    'validate_analysis_result',
]


def export_analysis_result(tables, *, notes=None):
    """Export plain table dictionaries to v1 UTF-8 JSON bytes. Never truncate."""
    value = {'version': 1, 'kind': 'analysis_result', 'tables': tables}
    if notes is not None:
        value['notes'] = notes
    normalized = normalize(value)
    # iterencode bounds allocation even when independent string/cell caps fit.
    chunks, size = [], 0
    for chunk in json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(',', ':')
    ).iterencode(normalized):
        chunk = chunk.encode('utf-8')
        size += len(chunk)
        require(size <= MAX_BYTES)
        chunks.append(chunk)
    return b''.join(chunks)


def dataframe_table(frame, *, label=''):
    """Export a bounded pandas DataFrame, excluding its index; never truncate.

    None/pd.NA/pd.NaT become null. NaN/infinity and date/decimal/object
    cells are rejected. Shape is checked before row materialization.
    """
    import numpy as np
    import pandas as pd

    require(type(frame) is pd.DataFrame)
    rows, columns = frame.shape
    require(rows <= MAX_ROWS and 1 <= columns <= MAX_COLUMNS and rows * columns <= MAX_CELLS)
    from .validation.analysis_result import MAX_LABEL, scalar, text

    names = [text(c, MAX_LABEL) for c in frame.columns]
    require(all(names) and len(set(names)) == len(names))
    text(label, MAX_LABEL)
    output = []
    for row in frame.itertuples(index=False, name=None):
        values = []
        for cell in row:
            if cell is pd.NA or cell is pd.NaT:
                cell = None
            elif isinstance(cell, (np.bool_, np.integer, np.floating)):
                require(not isinstance(cell, np.floating) or cell.dtype.itemsize <= 8)
                cell = cell.item()
            values.append(scalar(cell))
        output.append(values)
    table = {'label': label, 'columns': names, 'rows': output}
    export_analysis_result([table])  # enforce the complete document byte budget too
    return table
