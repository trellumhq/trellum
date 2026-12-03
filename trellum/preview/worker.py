"""Fixed installed-package stdin/stdout entrypoint for private preparation.

No project discovery, generated imports or caller-selected configuration.
The host supplies OS isolation and hard resource/transport limits.
"""
from __future__ import annotations

import base64
import hashlib
import json
import resource
import sys
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from trellum import __version__
from trellum.licensing import LICENSE_ID, source_url
from trellum.preview import PreviewError, render_preview, validate_preview
from trellum.preview.analysis_document import (
    DOCUMENT_KIND,
    MAX_DOCUMENT_INPUT_BYTES,
    MAX_DOCUMENT_OUTPUT_BYTES,
    render_analysis_document,
)
from trellum.validation.private_preview import MAX_BYTES, _parse

MAX_OUTPUT = 16 * 1024 * 1024
PROTOCOL = 1


class _Scripts(HTMLParser):
    """Hash the installed executable assets after native reconstruction.

    Document strings cannot introduce tags: native sinks escape them and the
    embedded JSON escapes HTML delimiters. Non-executable JSON needs no grant.
    """
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.active = False
        self.parts = []
        self.hashes = []
        self.unsafe = False

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        for name in attr_map:
            if isinstance(name, str) and name.lower().startswith('on'):
                self.unsafe = True
        if tag == 'script':
            if 'src' in attr_map:
                self.unsafe = True
            self.active = attr_map.get('type') != 'application/json'
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.active:
            digest = hashlib.sha256(''.join(self.parts).encode()).digest()
            self.hashes.append("'sha256-" + base64.b64encode(digest).decode() + "'")
            self.active = False


def _inject_csp(document, hashes, *, img_src):
    policy = ("default-src 'none'; connect-src 'none'; object-src 'none'; "
              "base-uri 'none'; form-action 'none'; frame-src 'none'; "
              f"worker-src 'none'; img-src {img_src}; font-src 'none'; media-src 'none'; "
              "script-src " + ' '.join(sorted(set(hashes))) + "; "
              "script-src-attr 'none'; style-src 'unsafe-inline'")
    return document.replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="'
                            + escape(policy, quote=True) + '">', 1)


def _envelope(title, document, *, max_output):
    result = {'protocol': PROTOCOL, 'title': title, 'html': document,
              'runtime': __version__, 'source_url': source_url(), 'licence': LICENSE_ID,
              'licence_text': Path(__file__).resolve().parents[1].joinpath('LICENSE').read_text()}
    if len(json.dumps(result, ensure_ascii=True).encode()) > max_output:
        raise PreviewError('$', 'prepared output exceeds limit', 'resource-limit')
    return result


def prepare(payload):
    parsed = _parse(payload)
    if isinstance(parsed, dict) and parsed.get('kind') == DOCUMENT_KIND:
        if (isinstance(payload, (bytes, bytearray)) and len(payload) > MAX_DOCUMENT_INPUT_BYTES
                or isinstance(payload, str) and len(payload.encode('utf-8', errors='ignore')) > MAX_DOCUMENT_INPUT_BYTES):
            raise PreviewError('$', 'document payload exceeds 4 MiB', 'resource-limit')
        title, document = render_analysis_document(parsed)
        scripts = _Scripts()
        scripts.feed(document)
        expected = json.loads(Path(__file__).with_name('analysis-script-hashes.json').read_text())
        if scripts.unsafe or len(scripts.hashes) != len(expected) or set(scripts.hashes) != set(expected):
            raise ValueError('Installed analysis script hash manifest is stale')
        document = _inject_csp(document, scripts.hashes, img_src='data:')
        return _envelope(title, document, max_output=MAX_DOCUMENT_OUTPUT_BYTES)

    doc = validate_preview(parsed)
    document = render_preview(doc)
    scripts = _Scripts()
    scripts.feed(document)
    expected = json.loads(Path(__file__).with_name('script-hashes.json').read_text())
    if scripts.unsafe or set(scripts.hashes) != set(expected):
        raise ValueError('Installed script hash manifest is stale')
    document = _inject_csp(document, scripts.hashes, img_src="'none'")
    return _envelope(doc['title'], document, max_output=MAX_OUTPUT)


def main():
    resource.setrlimit(resource.RLIMIT_NPROC, (16, 16))
    try:
        payload = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            raise ValueError('Input limit')
        output = prepare(payload)
    except PreviewError as exc:
        # Paths/options and raw validation messages can contain generated text.
        # Only reviewed code values cross this boundary.
        code = exc.code if exc.code in {'invalid-preview', 'unsupported-content',
                                       'unsupported-version', 'resource-limit'} else 'invalid-preview'
        output = {'protocol': PROTOCOL, 'error': code}
    except Exception:
        output = {'protocol': PROTOCOL, 'error': 'preparation-failed'}
    sys.stdout.buffer.write(json.dumps(output, ensure_ascii=True, separators=(',', ':')).encode())


if __name__ == '__main__':
    main()
