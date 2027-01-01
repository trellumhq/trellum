"""Only synthetic ordinary generators are executed by these loader tests."""
import csv
import json
import sys

import pytest

from trellum.preview import PreviewError, render_preview, validate_preview
from trellum.preview.build import build_preview, main


def fixture(tmp_path, body=None):
    root = tmp_path / 'reports' / 'synthetic'
    root.mkdir(parents=True)
    (root / 'report.yaml').write_text('name: Synthetic\n')
    (root / 'helper.py').write_text('TITLE = "Relative helper"\n')
    (root / 'generator.py').write_text('''from trellum.report import BaseReport
from trellum.components import DataSource, DataTable, FilterBar
from .helper import TITLE
import pandas as pd
class Report(BaseReport):
    def generate(self, ctx):
''' + (body or '''        frame = pd.DataFrame({'group': ['A', 'B'], 'value': [10, 20]})
        ctx.add_section(TITLE, [DataSource('source', frame),
            FilterBar('source', frame, [{'column': 'group'}]),
            DataTable(frame, 'Rows', dataset_id='source')])
'''))
    return root


@pytest.mark.parametrize('package_init', [False, True])
@pytest.mark.parametrize('module_import', [False, True])
def test_ordinary_helpers_data_and_filter(tmp_path, monkeypatch, package_init, module_import):
    # Exercise a fresh process's import state, independent of earlier builds.
    for name in tuple(sys.modules):
        if name == 'reports' or name.startswith('reports.'):
            monkeypatch.delitem(sys.modules, name)
    root = fixture(tmp_path)
    if package_init:
        (root / '__init__.py').write_text('')
    if module_import:
        generator = root / 'generator.py'
        generator.write_text(generator.read_text().replace(
            'from .helper import TITLE', 'from . import helper\nTITLE = helper.TITLE'))
    payload = build_preview(root)
    doc = validate_preview(payload)
    assert doc['sections'][0]['title'] == 'Relative helper'
    assert doc['datasets'][0]['rows'] == [['A', 10], ['B', 20]]
    assert 'Relative helper' in render_preview(payload)
    assert doc['sections'][0]['components'][1]['type'] == 'FilterBar'


@pytest.mark.parametrize('package_init', [False, True])
@pytest.mark.parametrize('module_import', [False, True])
def test_consecutive_builds_use_their_own_relative_helpers(tmp_path, package_init, module_import):
    # Same package name in one interpreter; keep its imports between builds.
    for directory, title in (('first', 'First helper'), ('second', 'Second helper')):
        root = fixture(tmp_path / directory)
        (root / 'helper.py').write_text(f'TITLE = {title!r}\n')
        if package_init:
            (root / '__init__.py').write_text('')
        if module_import:
            generator = root / 'generator.py'
            generator.write_text(generator.read_text().replace(
                'from .helper import TITLE', 'from . import helper\nTITLE = helper.TITLE'))
        doc = validate_preview(build_preview(root))
        assert doc['sections'][0]['title'] == title


@pytest.mark.heavy
def test_stock_table_build_preserves_all_rows(tmp_path):
    columns = ['SKU', 'Product', 'Warehouse', 'Units', 'Reorder point']
    products = ('Canvas tool roll', 'Steel garden trowel', 'Ceramic plant pot', 'Cedar window box')
    warehouses = ('Rotterdam', 'Utrecht', 'Nijmegen', 'Eindhoven')
    rows = [
        [f'SKU-{serial}', products[serial % len(products)],
         warehouses[(serial // len(products)) % len(warehouses)],
         serial * 13 % 225, 15 + serial % 30]
        for serial in range(1, 20_466)
    ]
    root = fixture(tmp_path, '''        from pathlib import Path
        frame = pd.read_csv(Path(__file__).with_name('stock.csv'))
        ctx.add_section('Stock on hand', [DataTable(frame, 'Current stock', static=True, max_rows=200)])
''')
    (root / 'report.yaml').write_text('name: Synthetic warehouse stock\n')
    with (root / 'stock.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(rows)

    out = tmp_path / 'result.json'
    main([str(root), '--output', str(out)])
    payload = out.read_bytes()
    assert 1024 * 1024 < len(payload) < 8 * 1024 * 1024
    [dataset] = validate_preview(payload)['datasets']
    assert [column['name'] for column in dataset['columns']] == columns
    assert dataset['rows'] == rows

    html = render_preview(payload)
    script = html.split('<script id="fw-preview-data" type="application/json">', 1)[1]
    [table] = json.loads(script.split('</script>', 1)[0])['components'].values()
    assert table['type'] == 'table'
    assert table['columns'] == columns
    assert table['totalRows'] == len(rows)
    assert table['maxRows'] == 200
    assert len(table['rows']) == len(rows)
    assert table['rawRows'] == rows


@pytest.mark.parametrize('body', ['        raise RuntimeError("synthetic failure")\n',
    '        ctx.custom_html = "<p>unsupported</p>"\n'])
def test_failed_build_has_no_output(tmp_path, body):
    root = fixture(tmp_path, body)
    out = tmp_path / 'result.json'
    with pytest.raises((RuntimeError, PreviewError, AttributeError)):
        main([str(root), '--output', str(out)])
    assert not out.exists()


def test_existing_output_refused(tmp_path):
    out = tmp_path / 'result.json'
    out.write_bytes(b'old')
    with pytest.raises(SystemExit):
        main([str(fixture(tmp_path)), '--output', str(out)])
    assert out.read_bytes() == b'old'


@pytest.mark.heavy
def test_export_resource_failure_has_no_artifact(tmp_path):
    root = fixture(tmp_path, "        ctx.add_section('Too much', [DataTable(pd.DataFrame({'value': list(range(250001))}), 'Rows')])\n")
    out = tmp_path / 'result.json'
    with pytest.raises(PreviewError) as error:
        main([str(root), '--output', str(out)])
    assert error.value.code == 'resource-limit'
    assert not out.exists()


@pytest.mark.heavy
def test_export_byte_limit_failure_has_no_artifact(tmp_path):
    root = fixture(tmp_path, '''        frame = pd.DataFrame({'value': ['x' * 4096] * 2049})
        ctx.add_section('Too much', [DataTable(frame, 'Rows', static=True)])
''')
    out = tmp_path / 'result.json'
    with pytest.raises(PreviewError, match='JSON exceeds 8388608 bytes') as error:
        main([str(root), '--output', str(out)])
    assert error.value.code == 'resource-limit'
    assert not out.exists()


@pytest.mark.parametrize('config', ['kind: analysis\n', 'disabled: true\n'])
def test_unsupported_config_rejected_before_import(tmp_path, config):
    root = fixture(tmp_path)
    (root / 'report.yaml').write_text(config)
    (root / 'generator.py').write_text('raise AssertionError("must not load")')
    with pytest.raises(PreviewError):
        build_preview(root)
