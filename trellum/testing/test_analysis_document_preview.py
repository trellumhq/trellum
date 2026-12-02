"""Pure in-memory validation and isolated rendering for version-1 Analysis documents."""
from __future__ import annotations

import base64
import html
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from PIL import Image

from trellum.preview.analysis_document import (
    DOCUMENT_KIND,
    DOCUMENT_VERSION,
    MAX_DOCUMENT_INPUT_BYTES,
    MAX_DOCUMENT_OUTPUT_BYTES,
    render_analysis_document,
    validate_document_payload,
)
from trellum.preview.worker import prepare
from trellum.validation.private_preview import PreviewError


def _png_bytes(width: int = 16, height: int = 12, color: str = 'navy') -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (width, height), color).save(buf, format='PNG')
    return buf.getvalue()


def _sidecar_json(**overrides) -> str:
    data = {
        'report_slug': 'revenue',
        'report_name': '<Revenue & Margin>',
        'url': 'https://example.test/r/revenue/',
        'component_id': 'fw_c1',
        'component_title': 'Monthly Revenue',
        'captured_at': '2026-10-07T10:00:00Z',
        'source_built_at': '2026-10-06T09:00:00Z',
        'filters': {'region': '<EMEA>'},
    }
    data.update(overrides)
    return json.dumps(data)


def _article_payload(
    *,
    slug: str = 'checkout-finding',
    markdown: str = '## Finding\n\nConversion dipped.\n\n![Monthly Revenue chart](evidence/revenue.png)\n\nSee [docs](https://example.test/docs).\n',
    manifest_extra: str = '',
    evidence: dict | None = None,
):
    return {
        'kind': DOCUMENT_KIND,
        'version': DOCUMENT_VERSION,
        'slug': slug,
        'files': [
            {
                'path': f'reports/{slug}/report.yaml',
                'content': f'kind: analysis\nslug: {slug}\nname: Checkout <Finding>\nauthor: Analytics\n{manifest_extra}',
            },
            {
                'path': f'reports/{slug}/content.md',
                'content': markdown,
            },
        ],
        'evidence': evidence if evidence is not None else {
            'revenue': {
                'png_base64': base64.b64encode(_png_bytes()).decode('ascii'),
                'sidecar_json': _sidecar_json(),
            }
        },
    }


def _presentation_payload(
    *,
    slug: str = 'board-deck',
    slides_yaml: str | None = None,
    evidence: dict | None = None,
):
    slides = slides_yaml or (
        'version: 1\n'
        'slides:\n'
        '  - id: intro\n'
        '    layout: title\n'
        '    title: Q3 Revenue <Review>\n'
        '    text: Key takeaways across EMEA.\n'
        '  - id: chart-slide\n'
        '    layout: image-text\n'
        '    title: Regional trend\n'
        '    text: Revenue accelerated in Q3.\n'
        '    image: evidence/revenue.png\n'
        '    alt: Monthly Revenue trend chart\n'
    )
    return {
        'kind': DOCUMENT_KIND,
        'version': DOCUMENT_VERSION,
        'slug': slug,
        'files': [
            {
                'path': f'reports/{slug}/report.yaml',
                'content': f'kind: analysis\nformat: presentation\nslug: {slug}\nname: Board Deck\n',
            },
            {
                'path': f'reports/{slug}/slides.yaml',
                'content': slides,
            },
        ],
        'evidence': evidence if evidence is not None else {
            'revenue': {
                'png_base64': base64.b64encode(_png_bytes()).decode('ascii'),
                'sidecar_json': _sidecar_json(),
            }
        },
    }


def test_article_and_presentation_render_embedded_png_and_captions():
    title, html_doc = render_analysis_document(_article_payload())
    assert title == 'Checkout <Finding>'
    assert 'Checkout &lt;Finding&gt;' in html_doc
    assert 'data:image/png;base64,' in html_doc
    assert '&lt;Revenue &amp; Margin&gt;' in html_doc
    assert 'data-fw-external-link="1"' in html_doc
    assert 'trellum-enlarge-link' not in html_doc

    pres_title, pres_html = render_analysis_document(_presentation_payload())
    assert pres_title == 'Board Deck'
    assert 'fw-presentation-toc' in pres_html and 'fw-slide' in pres_html
    assert 'data:image/png;base64,' in pres_html
    assert 'slide-chart-slide' in pres_html


def test_worker_prepare_enforces_analysis_hashes_and_csp():
    prepared = prepare(_article_payload())
    assert prepared['title'] == 'Checkout <Finding>'
    html_doc = prepared['html']
    assert 'img-src data:' in html_doc
    assert 'default-src &#x27;none&#x27;' in html_doc
    expected_hashes = json.loads(
        Path(__file__).resolve().parents[1].joinpath('preview/analysis-script-hashes.json').read_text()
    )
    assert len(expected_hashes) == 2
    for digest in expected_hashes:
        assert html.escape(digest, quote=True) in html_doc

    # Subprocess execution matching isolated worker entrypoint
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    proc = subprocess.run(
        [sys.executable, '-B', '-m', 'trellum.preview.worker'],
        input=json.dumps(_presentation_payload()).encode('utf-8'),
        capture_output=True,
        check=True,
        env=env,
    )
    out = json.loads(proc.stdout.decode('utf-8'))
    assert out['title'] == 'Board Deck'
    assert 'img-src data:' in out['html']


@pytest.mark.parametrize('mutator', [
    'wrong_kind',
    'remote_image',
    'path_traversal',
    'missing_evidence',
    'duplicate_yaml_key',
    'yaml_anchor',
    'forbidden_manifest_key',
    'bad_png',
    'case_collision',
])
def test_validation_rejects_untrusted_or_malformed_inputs(mutator):
    payload = _article_payload()
    if mutator == 'wrong_kind':
        payload['kind'] = 'report'
    elif mutator == 'remote_image':
        payload = _article_payload(markdown='![alt](https://evil.example/a.png)\n')
    elif mutator == 'path_traversal':
        payload = _article_payload(markdown='![alt](../secret.png)\n')
    elif mutator == 'missing_evidence':
        payload = _article_payload(markdown='![alt](evidence/missing.png)\n')
    elif mutator == 'duplicate_yaml_key':
        payload['files'][0]['content'] = 'kind: analysis\nslug: checkout-finding\nname: One\nname: Two\n'
    elif mutator == 'yaml_anchor':
        payload['files'][0]['content'] = 'kind: analysis\nslug: checkout-finding\nname: &a Anch\ndescription: *a\n'
    elif mutator == 'forbidden_manifest_key':
        payload = _article_payload(manifest_extra='data_sources:\n  pg: {}\n')
    elif mutator == 'bad_png':
        payload['evidence']['revenue']['png_base64'] = base64.b64encode(b'not-a-png').decode('ascii')
    elif mutator == 'case_collision':
        payload['evidence']['Revenue'] = dict(payload['evidence']['revenue'])
    with pytest.raises(PreviewError):
        render_analysis_document(payload)


def test_raw_html_is_escaped_and_never_rendered():
    payload = _article_payload(markdown='## Title\n\n<script>alert(1)</script>\n\n![alt](evidence/revenue.png)\n')
    _, html_doc = render_analysis_document(payload)
    assert '<script>alert(1)</script>' not in html_doc
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html_doc


def test_size_limits_rejected():
    oversized = b'{' + b' ' * (MAX_DOCUMENT_INPUT_BYTES + 10)
    with pytest.raises(PreviewError) as exc_info:
        validate_document_payload(oversized)
    assert exc_info.value.code == 'resource-limit'
    assert MAX_DOCUMENT_OUTPUT_BYTES == 8 * 1024 * 1024


@pytest.mark.parametrize('bad_case', [
    'unhashable_yaml_key',
    'non_string_manifest_key',
    'surrogate_content',
    'surrogate_sidecar',
    'bad_expires_at',
    'bad_expiry_timezone',
    'pixel_bomb',
])
def test_malformed_yaml_surrogates_expiry_and_pixel_bomb_raise_preview_error(bad_case):
    payload = _article_payload()
    if bad_case == 'unhashable_yaml_key':
        payload['files'][0]['content'] = 'kind: analysis\nslug: checkout-finding\n{[1, 2]: a}\n'
    elif bad_case == 'non_string_manifest_key':
        payload['files'][0]['content'] = 'kind: analysis\nslug: checkout-finding\n123: bad\n'
    elif bad_case == 'surrogate_content':
        payload['files'][1]['content'] = 'bad \ud800 text ![c](evidence/revenue.png)'
    elif bad_case == 'surrogate_sidecar':
        payload['evidence']['revenue']['sidecar_json'] = '{"x":"\ud800"}'
    elif bad_case == 'bad_expires_at':
        payload['files'][0]['content'] += 'expires_at: "not-a-timestamp"\n'
    elif bad_case == 'bad_expiry_timezone':
        payload['files'][0]['content'] += 'expiry_timezone: "Mars/Olympus"\n'
    elif bad_case == 'pixel_bomb':
        payload['evidence']['revenue']['png_base64'] = base64.b64encode(_png_bytes(5000, 10)).decode('ascii')
    with pytest.raises(PreviewError) as exc_info:
        validate_document_payload(payload)
    if bad_case == 'pixel_bomb':
        assert exc_info.value.code == 'resource-limit'


def test_user_supplied_import_caption_and_oversized_worker_output(monkeypatch):
    payload = _article_payload()
    sidecar = json.loads(payload['evidence']['revenue']['sidecar_json'])
    sidecar['user_supplied'] = True
    payload['evidence']['revenue']['sidecar_json'] = json.dumps(sidecar)
    _, html_doc = render_analysis_document(payload)
    assert 'Imported · user supplied' in html_doc

    from trellum.preview import worker
    monkeypatch.setattr(worker, 'MAX_DOCUMENT_OUTPUT_BYTES', 64)
    with pytest.raises(PreviewError) as exc_info:
        prepare(payload)
    assert exc_info.value.code == 'resource-limit'
