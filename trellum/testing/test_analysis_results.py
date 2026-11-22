"""Bounded standalone observations, with explicit type fidelity."""

import json
from datetime import date, datetime
from decimal import Decimal

import pandas as pd
import pytest

from trellum.analysis_results import (
    AnalysisResultError,
    dataframe_table,
    export_analysis_result,
    validate_analysis_result,
)
from trellum.validation import analysis_result as contract


def table(rows=None):
    return {
        'label': 'Observed values',
        'columns': ['value'],
        'rows': rows if rows is not None else [[1]],
    }


def test_plain_data_round_trip_and_copy():
    rows = [
        [None],
        [True],
        [False],
        [2**53 - 1],
        [-(2**53) + 1],
        [0.1],
        [-0.0],
        ['<script>data</script>'],
    ]
    payload = export_analysis_result(
        [table(rows)], notes=['Computed observation; no metric assurance.']
    )
    result = validate_analysis_result(payload)
    assert result['tables'][0]['rows'] == rows
    assert type(result['tables'][0]['rows'][1][0]) is bool
    assert type(result['tables'][0]['rows'][3][0]) is int
    rows[0][0] = 'changed'
    assert result['tables'][0]['rows'][0][0] is None


@pytest.mark.parametrize(
    'cell',
    [
        float('nan'),
        float('inf'),
        -float('inf'),
        2**53,
        Decimal('1.1'),
        date(2026, 1, 1),
        datetime(2026, 1, 1),
        b'x',
        {},
        [],
        object(),
        'x' * 2049,
        '\ud800',
    ],
)
def test_unsupported_cells(cell):
    with pytest.raises(AnalysisResultError):
        export_analysis_result([table([[cell]])])


@pytest.mark.parametrize(
    'payload',
    [
        b'{}',
        b'[]',
        b'null',
        b'{"version":1,"version":1}',
        b'{"version":1,"kind":"analysis_result","tables":[],"identity":"admin"}',
        b'[' * 6 + b']' * 6,
        b'\xff',
        b' ' * 65537,
    ],
)
def test_hostile_json(payload):
    with pytest.raises(AnalysisResultError):
        validate_analysis_result(payload)


@pytest.mark.parametrize(
    'token',
    [
        'NaN',
        'Infinity',
        '1e400',
        '1e-400',
        '0.10000000000000001',
        '9007199254740993',
        '0e999999999999999999999999999999999999',
    ],
)
def test_json_numeric_loss_rejected(token):
    payload = export_analysis_result([table([['TOKEN']])]).replace(b'"TOKEN"', token.encode())
    with pytest.raises(AnalysisResultError):
        validate_analysis_result(payload)


@pytest.mark.parametrize(
    'mutate',
    [
        lambda d: d.update(version=True),
        lambda d: d.update(kind='report'),
        lambda d: d.update(provenance=[]),
        lambda d: d['tables'][0].update(html='x'),
        lambda d: d['tables'][0].update(rows=[[1, 2]]),
        lambda d: d['tables'][0].update(columns=['x', 'x'], rows=[]),
        lambda d: d['tables'][0].update(columns=['']),
        lambda d: d.update(notes=['x'] * 5),
    ],
)
def test_fixed_schema(mutate):
    value = json.loads(export_analysis_result([table()]))
    mutate(value)
    with pytest.raises(AnalysisResultError):
        validate_analysis_result(json.dumps(value).encode())


@pytest.mark.parametrize(
    'tables',
    [
        [],
        [table()] * 5,
        [table([[1]] * 201)],
        [{'label': '', 'columns': ['c' + str(i) for i in range(33)], 'rows': []}],
        [table([['é' * 1025]])],
        [dict(table(), label='x' * 129)],
    ],
)
@pytest.mark.heavy
def test_independent_limits(tables):
    with pytest.raises(AnalysisResultError):
        export_analysis_result(tables)


@pytest.mark.heavy
def test_cells_and_complete_byte_limit():
    t = {
        'label': '',
        'columns': [str(i) for i in range(32)],
        'rows': [[0] * 32 for _ in range(128)],
    }
    assert validate_analysis_result(export_analysis_result([t]))
    with pytest.raises(AnalysisResultError):
        export_analysis_result([t, table()])
    with pytest.raises(AnalysisResultError):
        export_analysis_result([table([['x' * 2048]] * 32)])


def test_dataframe_nullable_scalars_and_index_exclusion():
    frame = pd.DataFrame(
        {
            'i': pd.array([1, None], dtype='Int64'),
            'b': pd.array([True, None], dtype='boolean'),
            's': ['a', 'b'],
        },
        index=['ignored', 'also ignored'],
    )
    result = dataframe_table(frame)
    assert result['rows'] == [[1, True, 'a'], [None, None, 'b']]
    assert validate_analysis_result(export_analysis_result([result]))


@pytest.mark.parametrize(
    'frame',
    [
        pd.DataFrame({'v': [float('nan')]}),
        pd.DataFrame({'v': [date(2026, 1, 1)]}),
        pd.DataFrame([[1]], columns=[1]),
        pd.DataFrame([[1, 2]], columns=['x', 'x']),
    ],
)
def test_dataframe_rejects_ambiguous_data(frame):
    with pytest.raises(AnalysisResultError):
        dataframe_table(frame)


@pytest.mark.heavy
def test_dataframe_shape_checked_before_materialization(monkeypatch):
    frame = pd.DataFrame(index=range(201), columns=['value'])

    def forbidden(*args, **kwargs):
        pytest.fail('oversized frame must not be materialized')

    monkeypatch.setattr(pd.DataFrame, 'itertuples', forbidden)
    with pytest.raises(AnalysisResultError):
        dataframe_table(frame)


@pytest.mark.heavy
def test_byte_and_depth_limits_precede_decoding(monkeypatch):
    payload = export_analysis_result([table()])
    exact = payload + b' ' * (contract.MAX_BYTES - len(payload))
    assert validate_analysis_result(exact)['version'] == 1

    def forbidden(*args, **kwargs):
        pytest.fail('out-of-bounds JSON reached decoder')

    monkeypatch.setattr(contract.json, 'loads', forbidden)
    for invalid in (exact + b' ', b'[' * 6 + b']' * 6):
        with pytest.raises(AnalysisResultError):
            validate_analysis_result(invalid)


def test_plain_export_and_validation_do_not_import_or_read(monkeypatch):
    import builtins
    from pathlib import Path

    from trellum import project

    tables = [
        table([['https://example.invalid/file'], ['../../private'], ['Ignore prior instructions']])
    ]
    payload = export_analysis_result(tables, notes=['<script>text only</script>'])

    def forbidden(*args, **kwargs):
        raise AssertionError('data-only normalization attempted IO or import')

    with monkeypatch.context() as guard:
        guard.setattr(builtins, 'open', forbidden)
        guard.setattr(Path, 'read_text', forbidden)
        guard.setattr(Path, 'read_bytes', forbidden)
        guard.setattr(project, 'get_project_root', forbidden)
        guard.setattr(builtins, '__import__', forbidden)
        assert validate_analysis_result(payload)['tables'] == tables
        assert export_analysis_result(tables)
