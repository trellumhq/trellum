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
from trellum.validation.private_preview import MAX_BYTES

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

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.active = dict(attrs).get('type') != 'application/json'
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.active:
            digest = hashlib.sha256(''.join(self.parts).encode()).digest()
            self.hashes.append("'sha256-" + base64.b64encode(digest).decode() + "'")
            self.active = False


def prepare(payload):
    doc = validate_preview(payload)
    document = render_preview(doc)
    scripts = _Scripts()
    scripts.feed(document)
    expected = json.loads(Path(__file__).with_name('script-hashes.json').read_text())
    if set(scripts.hashes) != set(expected):
        raise ValueError('Installed script hash manifest is stale')
    policy = ("default-src 'none'; connect-src 'none'; object-src 'none'; "
              "base-uri 'none'; form-action 'none'; frame-src 'none'; "
              "worker-src 'none'; img-src 'none'; font-src 'none'; media-src 'none'; "
              "script-src " + ' '.join(sorted(set(scripts.hashes))) + "; "
              "script-src-attr 'none'; style-src 'unsafe-inline'")
    document = document.replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="'
                                + escape(policy, quote=True) + '">', 1)
    result = {'protocol': PROTOCOL, 'title': doc['title'], 'html': document,
              'runtime': __version__, 'source_url': source_url(), 'licence': LICENSE_ID,
              'licence_text': Path(__file__).resolve().parents[1].joinpath('LICENSE').read_text()}
    if len(json.dumps(result, ensure_ascii=True).encode()) > MAX_OUTPUT:
        raise ValueError('Output limit')
    return result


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
