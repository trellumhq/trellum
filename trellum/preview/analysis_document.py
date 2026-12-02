"""Pure in-memory validation and isolated rendering for version-1 Analysis documents.

Never imports Django or portal modules, and never touches the filesystem during
rendering so it operates inside `--fsize=0` sandboxed workers.
"""
from __future__ import annotations

import base64
import binascii
from datetime import datetime
import html
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from trellum.analysis import (
    Article,
    Presentation,
    render_article_markdown,
    render_presentation_markup,
    validate_slides_document,
)
from trellum.analysis_capture import PNG_SIGNATURE, safe_name, validate_png, validate_source
from trellum.assets import load_css, load_js
from trellum.components.base import RenderContext
from trellum.licensing import embedded_source_notice_html
from trellum.review.inject import native_overlay_js
from trellum.themes.dark import DarkTheme
from trellum.validation.private_preview import fail, _parse

DOCUMENT_KIND = 'analysis_document'
DOCUMENT_VERSION = 1
MAX_CAPTURES = 8
MAX_PNG_BYTES = 1024 * 1024
MAX_IMAGE_DIMENSION = 4096
MAX_IMAGE_PIXELS = 8_000_000
MAX_SIDECAR_BYTES = 16 * 1024
MAX_MATERIALIZED_SOURCE_BYTES = 2 * 1024 * 1024
MAX_DOCUMENT_INPUT_BYTES = 4 * 1024 * 1024
MAX_DOCUMENT_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_IMAGE_OCCURRENCES = 16
MAX_EXPANDED_IMAGE_B64_BYTES = 6 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SLIDES_YAML_BYTES = 512 * 1024
MAX_MARKDOWN_BYTES = 512 * 1024

ALLOWED_MANIFEST_KEYS = frozenset({
    'slug', 'kind', 'name', 'description', 'author', 'category', 'tags',
    'format', 'presentation_view', 'hidden', 'expires_at', 'expiry_timezone',
    'display', 'initial_audience',
})
FORBIDDEN_MANIFEST_KEYS = frozenset({
    'schedule', 'data_sources', 'plugins', 'queries', 'extra_cdn', 'recovery',
})
SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,199}$')


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader subclass that rejects duplicate mapping keys."""


def _construct_mapping_unique(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            exists = key in mapping
        except TypeError:
            raise ValueError('YAML mapping keys must be scalar hashable values.') from None
        if exists:
            raise ValueError(f'Duplicate YAML key: {key!r}')
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_unique,
)


def parse_bounded_yaml(
    content: str,
    *,
    max_bytes: int = MAX_MANIFEST_BYTES,
    max_events: int = 5000,
    max_depth: int = 12,
) -> Any:
    """Safely parse bounded YAML with strict event/depth/anchor/duplicate-key limits."""
    if not isinstance(content, str):
        raise ValueError('YAML source must be UTF-8 text.')
    try:
        encoded = content.encode('utf-8', errors='strict')
    except UnicodeError:
        raise ValueError('YAML source must be valid UTF-8 text.') from None
    if len(encoded) > max_bytes:
        raise ValueError(f'YAML source exceeds {max_bytes} bytes.')
    if '\x00' in content:
        raise ValueError('YAML source cannot contain NUL bytes.')
    depth = 0
    try:
        for count, event in enumerate(yaml.parse(content, Loader=yaml.SafeLoader)):
            if count >= max_events:
                raise ValueError('YAML structure exceeds event budget.')
            if getattr(event, 'anchor', None) is not None or isinstance(event, yaml.AliasEvent):
                raise ValueError('YAML anchors and aliases are not supported.')
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > max_depth:
                    raise ValueError('YAML nesting exceeds limit.')
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        return yaml.load(content, Loader=_UniqueKeyLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f'Invalid YAML document: {exc}') from None


def validate_analysis_manifest(content: str, *, expected_slug: str | None = None) -> dict:
    """Validate bounded data-only manifest for kind: analysis."""
    config = parse_bounded_yaml(content, max_bytes=MAX_MANIFEST_BYTES)
    if not isinstance(config, dict):
        raise ValueError('report.yaml must be a YAML mapping.')
    if any(type(k) is not str for k in config):
        raise ValueError('Analysis report.yaml keys must be strings.')
    if config.get('kind') != 'analysis':
        raise ValueError("Analysis report.yaml must set kind: analysis.")
    if config.get('disabled'):
        raise ValueError('Analysis cannot declare disabled: true.')
    bad_forbidden = FORBIDDEN_MANIFEST_KEYS & set(config)
    if bad_forbidden:
        raise ValueError(f'Analysis report.yaml cannot declare: {", ".join(sorted(str(k) for k in bad_forbidden))}.')
    unknown = set(config) - ALLOWED_MANIFEST_KEYS
    if unknown:
        raise ValueError(f'Unsupported analysis report.yaml keys: {", ".join(sorted(str(k) for k in unknown))}.')
    slug = config.get('slug')
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise ValueError('Analysis report.yaml requires a valid lowercase slug.')
    if expected_slug is not None and slug != expected_slug:
        raise ValueError('Declared report.yaml slug must match the report directory.')
    fmt = config.get('format', 'article')
    if fmt not in ('article', 'presentation'):
        raise ValueError("Analysis format must be 'article' or 'presentation'.")
    if 'presentation_view' in config:
        if fmt != 'presentation':
            raise ValueError('presentation_view requires format: presentation.')
        if config['presentation_view'] not in ('document', 'slides'):
            raise ValueError("presentation_view must be 'document' or 'slides'.")
    if 'initial_audience' in config and config['initial_audience'] not in ('studio', 'private'):
        raise ValueError("initial_audience must be 'studio' or 'private'.")
    if 'hidden' in config and type(config['hidden']) is not bool:
        raise ValueError('hidden must be boolean.')
    for key, limit in (('name', 300), ('description', 8000), ('category', 200), ('author', 200), ('expiry_timezone', 64)):
        if key in config and config[key] is not None:
            if type(config[key]) is not str or len(config[key]) > limit:
                raise ValueError(f'Analysis {key} must be a bounded string.')
    if 'expires_at' in config and config['expires_at'] is not None:
        expires = config['expires_at']
        if isinstance(expires, datetime):
            if expires.tzinfo is None:
                raise ValueError('Analysis expires_at must include a timezone.')
        elif type(expires) is str:
            try:
                parsed_exp = datetime.fromisoformat(expires.replace('Z', '+00:00'))
            except ValueError:
                raise ValueError('Analysis expires_at must be an ISO timestamp with timezone.') from None
            if parsed_exp.tzinfo is None:
                raise ValueError('Analysis expires_at must include a timezone.')
        else:
            raise ValueError('Analysis expires_at must be an ISO timestamp with timezone.')
    if 'expiry_timezone' in config and config['expiry_timezone'] is not None:
        try:
            ZoneInfo(config['expiry_timezone'])
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError('Analysis expiry_timezone must be a valid IANA timezone.') from None
    if 'tags' in config and config['tags'] is not None:
        tags = config['tags']
        if type(tags) is not list or len(tags) > 64 or any(type(t) is not str or len(t) > 200 for t in tags):
            raise ValueError('Analysis tags must be at most 64 short strings.')
    if 'display' in config and config['display'] is not None:
        display = config['display']
        if type(display) is not dict or set(display) - {'priority'}:
            raise ValueError('Analysis display accepts only priority.')
        if 'priority' in display and display['priority'] is not None:
            prio = display['priority']
            if type(prio) is not int or not -(2 ** 31) <= prio < 2 ** 31:
                raise ValueError('Analysis display.priority must be an integer.')
    return config


def _script(source: str) -> str:
    return '<script>\n' + source.replace('</script', '<\\/script') + '\n</script>'


def validate_document_payload(raw: bytes | str | dict) -> dict:
    """Validate untrusted analysis-document JSON envelope before isolated rendering."""
    if isinstance(raw, (bytes, bytearray)) and len(raw) > MAX_DOCUMENT_INPUT_BYTES:
        fail('$', f'document payload exceeds {MAX_DOCUMENT_INPUT_BYTES} bytes', 'resource-limit')
    doc = _parse(raw)
    if type(doc) is not dict or set(doc) != {'kind', 'version', 'slug', 'files', 'evidence'}:
        fail('$', 'expected exact analysis_document v1 keys')
    if doc['kind'] != DOCUMENT_KIND:
        fail('$.kind', 'unsupported preview document kind', 'unsupported-content')
    if type(doc['version']) is not int or doc['version'] != DOCUMENT_VERSION:
        fail('$.version', 'unsupported analysis document version', 'unsupported-version')
    slug = doc['slug']
    if type(slug) is not str or not SLUG_RE.fullmatch(slug):
        fail('$.slug', 'invalid analysis slug')
    files = doc['files']
    if type(files) is not list or len(files) != 2:
        fail('$.files', 'expected exactly manifest and body files')
    by_path: dict[str, str] = {}
    total_materialized = 0
    root = f'reports/{slug}/'
    for idx, entry in enumerate(files):
        if type(entry) is not dict or set(entry) != {'path', 'content'}:
            fail(f'$.files[{idx}]', 'expected path and content')
        path, text_body = entry['path'], entry['content']
        if type(path) is not str or type(text_body) is not str or '\x00' in path or not path.startswith(root):
            fail(f'$.files[{idx}]', 'invalid file entry')
        if path in by_path or PurePosixPath(path).as_posix() != path:
            fail(f'$.files[{idx}].path', 'duplicate or unnormalized path')
        try:
            path.encode('utf-8', errors='strict')
            encoded = text_body.encode('utf-8', errors='strict')
        except UnicodeError:
            fail(f'$.files[{idx}].content', 'source text must be valid UTF-8')
        if '\x00' in text_body or len(encoded) > MAX_MARKDOWN_BYTES:
            fail(f'$.files[{idx}].content', 'source text invalid or exceeds byte limit', 'resource-limit')
        total_materialized += len(encoded)
        by_path[path] = text_body
    manifest_path = root + 'report.yaml'
    if manifest_path not in by_path:
        fail('$.files', 'missing report.yaml manifest')
    try:
        config = validate_analysis_manifest(by_path[manifest_path], expected_slug=slug)
    except ValueError as exc:
        fail('$.files.manifest', str(exc), 'unsupported-content')
    fmt = config.get('format', 'article')
    body_path = root + ('slides.yaml' if fmt == 'presentation' else 'content.md')
    if set(by_path) != {manifest_path, body_path}:
        fail('$.files', f'expected exactly {manifest_path} and {body_path}')
    slides = None
    if fmt == 'presentation':
        try:
            slides_doc = parse_bounded_yaml(by_path[body_path], max_bytes=MAX_SLIDES_YAML_BYTES)
            slides = validate_slides_document(slides_doc, max_slides=64)
        except ValueError as exc:
            fail('$.files.slides', str(exc))

    evidence = doc['evidence']
    if type(evidence) is not dict or len(evidence) > MAX_CAPTURES:
        fail('$.evidence', f'expected at most {MAX_CAPTURES} evidence items', 'resource-limit')
    normalized_evidence: dict[str, dict[str, Any]] = {}
    seen_folded: set[str] = set()
    for stem, item in evidence.items():
        if type(stem) is not str:
            fail('$.evidence', 'stem must be string')
        try:
            safe_name(stem)
        except ValueError as exc:
            fail(f'$.evidence[{stem!r}]', str(exc))
        if stem.casefold() in seen_folded:
            fail(f'$.evidence[{stem!r}]', 'case-colliding evidence stem')
        seen_folded.add(stem.casefold())
        if type(item) is not dict or set(item) != {'png_base64', 'sidecar_json'}:
            fail(f'$.evidence[{stem!r}]', 'expected png_base64 and sidecar_json')
        png_b64, sidecar_json = item['png_base64'], item['sidecar_json']
        if type(png_b64) is not str or type(sidecar_json) is not str:
            fail(f'$.evidence[{stem!r}]', 'expected string image and sidecar payloads')
        try:
            sidecar_encoded = sidecar_json.encode('utf-8', errors='strict')
        except UnicodeError:
            fail(f'$.evidence[{stem!r}].sidecar_json', 'sidecar must be valid UTF-8')
        if len(sidecar_encoded) > MAX_SIDECAR_BYTES:
            fail(f'$.evidence[{stem!r}].sidecar_json', 'sidecar exceeds 16 KiB', 'resource-limit')
        try:
            png_bytes = base64.b64decode(png_b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            fail(f'$.evidence[{stem!r}].png_base64', f'invalid PNG base64: {exc}')
        if len(png_bytes) > MAX_PNG_BYTES or not png_bytes.startswith(PNG_SIGNATURE):
            fail(f'$.evidence[{stem!r}]', 'PNG must be at most 1 MiB with valid PNG signature', 'resource-limit')
        try:
            validate_png(png_bytes, max_dimension=MAX_IMAGE_DIMENSION, max_pixels=MAX_IMAGE_PIXELS)
            source = validate_source(json.loads(sidecar_json))
        except (ValueError, TypeError) as exc:
            code = 'resource-limit' if 'exceed' in str(exc) or 'limit' in str(exc) else 'invalid-preview'
            fail(f'$.evidence[{stem!r}]', str(exc), code)
        sidecar_bytes = len(sidecar_encoded)
        total_materialized += len(png_bytes) + sidecar_bytes
        normalized_evidence[stem] = {
            'png_base64': base64.b64encode(png_bytes).decode('ascii'),
            'png_bytes': png_bytes,
            'source': source,
        }
    if total_materialized > MAX_MATERIALIZED_SOURCE_BYTES:
        fail('$', 'total materialized analysis source exceeds 2 MiB', 'resource-limit')

    return {
        'slug': slug,
        'config': config,
        'format': fmt,
        'view': config.get('presentation_view', 'document'),
        'markdown': by_path[body_path] if fmt == 'article' else None,
        'slides': slides,
        'evidence': normalized_evidence,
    }


def _in_memory_asset_resolver(evidence: dict[str, dict[str, Any]], counts: dict[str, Any]):
    def resolve(url: str):
        if urlsplit(url).scheme or url.startswith('//') or '\\' in url:
            raise ValueError('Analysis images must be local PNG evidence')
        relative = unquote(url).strip()
        if not relative.startswith('evidence/') or not relative.endswith('.png'):
            raise ValueError('Analysis images must reference evidence/<stem>.png')
        stem = relative[len('evidence/'):-len('.png')]
        if '/' in stem or stem not in evidence:
            raise ValueError(f'Unknown bound evidence stem: {relative}')
        counts['refs'] += 1
        if counts['refs'] > MAX_IMAGE_OCCURRENCES:
            raise ValueError(f'Analysis documents support at most {MAX_IMAGE_OCCURRENCES} image references')
        item = evidence[stem]
        counts['expanded_b64'] += len(item['png_base64'])
        if counts['expanded_b64'] > MAX_EXPANDED_IMAGE_B64_BYTES:
            raise ValueError('Expanded embedded image size exceeds output budget')
        counts['used'].add(stem)
        data_uri = 'data:image/png;base64,' + item['png_base64']
        return f'evidence/{stem}.png', data_uri, item['source']

    return resolve


def render_analysis_document(document: bytes | str | dict) -> tuple[str, str]:
    """Validate and render an Analysis article or presentation completely in memory."""
    doc = validate_document_payload(document)
    evidence = doc['evidence']
    counts = {'refs': 0, 'expanded_b64': 0, 'used': set()}
    resolver = _in_memory_asset_resolver(evidence, counts)
    try:
        if doc['format'] == 'presentation':
            markup = render_presentation_markup(
                doc['slides'],
                resolve_asset=resolver,
                view=doc['view'],
                allow_enlarge_link=False,
                allow_external_links=False,
            )
        else:
            markup = render_article_markdown(
                doc['markdown'],
                resolve_asset=resolver,
                allow_enlarge_link=False,
                allow_external_links=False,
            )
    except ValueError as exc:
        code = 'resource-limit' if 'budget' in str(exc) or 'most' in str(exc) else 'invalid-preview'
        fail('$', str(exc), code)

    if counts['used'] != set(evidence):
        unused = ', '.join(sorted(set(evidence) - counts['used']))
        fail('$.evidence', f'bound evidence must be referenced in the document ({unused})', 'unsupported-content')

    config = doc['config']
    title = config.get('name') or 'Analysis'
    author = config.get('author')
    full_markup = f'<p class="fw-article-author">By {html.escape(author)}</p>' + markup if author else markup
    full_markup = f'<h1 class="fw-article-title">{html.escape(title)}</h1>' + full_markup

    ctx = RenderContext(DarkTheme, plain_text=True)
    component = Presentation(full_markup, doc['view']) if doc['format'] == 'presentation' else Article(full_markup)
    body_html = component.render_html(ctx)
    css_parts = [
        DarkTheme.to_css_vars('[data-theme="trellum dark"]'),
        load_css('base.css'),
        component.css(),
        load_css('review.css'),
    ]
    scripts_html = (
        _script(load_js('runtime/presentation_player.js'))
        + '\n'
        + _script(native_overlay_js())
    )
    document_html = (
        '<!DOCTYPE html><html lang="en" data-theme="trellum dark"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{html.escape(title)}</title>'
        '<style>' + '\n'.join(css_parts) + '</style>'
        '</head><body data-content-kind="analysis" data-report-slug="'
        + html.escape(doc['slug'], quote=True) + '">'
        '<div class="fw-container">' + body_html + '</div>'
        + embedded_source_notice_html()
        + scripts_html
        + '</body></html>'
    )
    return title, document_html
