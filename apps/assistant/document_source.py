"""Validation and deterministic source binding for private Analysis documents."""
from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from trellum.analysis import (
    render_article_markdown,
    render_presentation_markup,
    validate_slides_document,
)
from trellum.analysis_capture import safe_name
from trellum.preview.analysis_document import (
    MAX_CAPTURES,
    MAX_IMAGE_OCCURRENCES,
    MAX_MANIFEST_BYTES,
    MAX_MARKDOWN_BYTES,
    MAX_MATERIALIZED_SOURCE_BYTES,
    MAX_SLIDES_YAML_BYTES,
    SLUG_RE,
    parse_bounded_yaml,
    validate_analysis_manifest,
)


def _work_error(message: str):
    from .work import WorkError
    return WorkError(message)


def parse_report_dir_paths(files) -> tuple[str, dict[str, str]]:
    """Validate normalized POSIX paths under a single `reports/<slug>/` directory."""
    if not isinstance(files, (list, tuple)) or not files or len(files) > 16:
        raise _work_error('Analysis source must contain bounded files under reports/<slug>/.')
    by_path: dict[str, str] = {}
    slug: str | None = None
    for entry in files:
        if not isinstance(entry, dict):
            raise _work_error('Invalid file entry in private source.')
        path = entry.get('path')
        content = entry.get('content')
        if not isinstance(path, str) or not isinstance(content, str) or '\x00' in path or '\x00' in content:
            raise _work_error('Source files must provide valid UTF-8 text.')
        try:
            path.encode('utf-8', errors='strict')
            content.encode('utf-8', errors='strict')
        except UnicodeError:
            raise _work_error('Source files must provide valid UTF-8 text.') from None
        if '\\' in path or path.startswith('/') or '..' in path.split('/'):
            raise _work_error('Invalid source path traversal.')
        if PurePosixPath(path).as_posix() != path:
            raise _work_error(f'Unnormalized source path: {path}')
        parts = path.split('/')
        if len(parts) < 3 or parts[0] != 'reports' or not SLUG_RE.fullmatch(parts[1]):
            raise _work_error('Analysis source files must live directly under reports/<slug>/.')
        if slug is None:
            slug = parts[1]
        elif parts[1] != slug:
            raise _work_error('All analysis source files must share one report slug.')
        if path in by_path:
            raise _work_error(f'Duplicate source path: {path}')
        by_path[path] = content
    assert slug is not None
    return slug, by_path


def _extract_paths_and_yaml(files) -> tuple[set[str], dict[str, str]]:
    paths: set[str] = set()
    by_path: dict[str, str] = {}
    if not isinstance(files, (list, tuple)):
        return paths, by_path
    for item in files:
        if isinstance(item, str):
            paths.add(item)
        elif isinstance(item, dict) and isinstance(item.get('path'), str):
            paths.add(item['path'])
            if isinstance(item.get('content'), str):
                by_path[item['path']] = item['content']
    return paths, by_path


def is_analysis_document_candidates(files) -> bool:
    """Path-only check identifying candidate native Analysis document drafts."""
    paths, _ = _extract_paths_and_yaml(files)
    if not paths or 'analysis.py' in paths or any(p.split('/')[-1] == 'generator.py' for p in paths):
        return False
    report_dirs = {p.split('/')[1] for p in paths if len(p.split('/')) >= 3 and p.startswith('reports/')}
    if len(report_dirs) != 1:
        return False
    slug = next(iter(report_dirs))
    if not SLUG_RE.fullmatch(slug):
        return False
    root = f'reports/{slug}/'
    return paths in ({root + 'report.yaml', root + 'content.md'}, {root + 'report.yaml', root + 'slides.yaml'})


def is_analysis_document_files(files) -> bool:
    """Return True when source files represent an `analysis_document` draft rather than code."""
    paths, by_path = _extract_paths_and_yaml(files)
    if not paths or 'analysis.py' in paths or any(p.split('/')[-1] == 'generator.py' for p in paths):
        return False
    if is_analysis_document_candidates(files):
        return True
    manifests = [p for p in paths if len(p.split('/')) == 3 and p.startswith('reports/') and p.endswith('/report.yaml')]
    if len(manifests) == 1 and manifests[0] in by_path:
        try:
            parsed = parse_bounded_yaml(by_path[manifests[0]], max_bytes=MAX_MANIFEST_BYTES)
        except ValueError:
            return False
        if isinstance(parsed, dict) and parsed.get('kind') == 'analysis':
            return True
    return False


def extract_document_image_refs(
    fmt: str,
    body_text: str,
    *,
    slides_doc: dict | None = None,
    view: str = 'document',
    known_evidence: dict[str, dict] | None = None,
) -> tuple[list[str], set[str]]:
    """Parse Markdown or Slides markup using trellum's renderer and validate evidence image refs."""
    ordered_refs: list[str] = []
    used_stems: set[str] = set()

    def resolve(url: str):
        if urlsplit(url).scheme or url.startswith('//') or '\\' in url:
            raise ValueError('Analysis images must reference local capture evidence (evidence/<stem>.png).')
        relative = unquote(url).strip()
        if not relative.startswith('evidence/') or not relative.endswith('.png'):
            raise ValueError('Analysis images must reference evidence/<stem>.png.')
        stem = relative[len('evidence/'):-len('.png')]
        if '/' in stem:
            raise ValueError('Analysis image references cannot contain nested paths.')
        safe_name(stem)
        if known_evidence is not None and stem not in known_evidence:
            raise ValueError(f'Referenced evidence capture {relative} is not attached/selected.')
        ordered_refs.append(stem)
        if len(ordered_refs) > MAX_IMAGE_OCCURRENCES:
            raise ValueError(f'Analysis documents support at most {MAX_IMAGE_OCCURRENCES} image references.')
        used_stems.add(stem)
        source = known_evidence[stem]['source'] if known_evidence and stem in known_evidence else {}
        return f'evidence/{stem}.png', f'evidence/{stem}.png', source

    try:
        if fmt == 'presentation':
            if slides_doc is None:
                slides_doc = validate_slides_document(parse_bounded_yaml(body_text, max_bytes=MAX_SLIDES_YAML_BYTES), max_slides=64)
            render_presentation_markup(
                slides_doc,
                resolve_asset=resolve,
                view=view,
                allow_enlarge_link=False,
                allow_external_links=False,
            )
        else:
            render_article_markdown(
                body_text,
                resolve_asset=resolve,
                allow_enlarge_link=False,
                allow_external_links=False,
            )
    except ValueError as exc:
        raise _work_error(str(exc)) from None
    return ordered_refs, used_stems


def _normalize_capture_entry(entry) -> dict:
    if isinstance(entry, tuple) and len(entry) == 2:
        stem, cap = entry
    elif isinstance(entry, dict) and 'stem' in entry and 'capture' in entry:
        stem, cap = entry['stem'], entry['capture']
    else:
        cap = entry
        stem = getattr(cap, 'stem', None) or getattr(cap, 'stem_hint', '')
    safe_stem = safe_name(str(stem))
    provenance = list(getattr(cap, 'provenance', []) or [])
    sidecar = {}
    origin_facts = getattr(cap, 'origin_facts', None) or {}
    if isinstance(origin_facts, dict) and isinstance(origin_facts.get('sidecar_meta'), dict):
        sidecar = origin_facts['sidecar_meta']
    return {
        'stem': safe_stem,
        'capture': cap,
        'source': sidecar,
        'png_sha256': getattr(cap, 'png_sha256', '') or '',
        'sidecar_sha256': getattr(cap, 'sidecar_sha256', '') or '',
        'png_byte_count': int(getattr(cap, 'png_byte_count', 0) or 0),
        'sidecar_byte_count': int(getattr(cap, 'sidecar_byte_count', 0) or 0),
        'provenance': provenance,
    }


def validate_analysis_document(files, *, captures=()) -> dict:
    """Validate an Analysis document file set and its bound capture references."""
    slug, by_path = parse_report_dir_paths(files)
    manifest_path = f'reports/{slug}/report.yaml'
    if manifest_path not in by_path:
        raise _work_error(f'Missing {manifest_path}.')
    manifest_text = by_path[manifest_path]
    if len(manifest_text.encode('utf-8')) > MAX_MANIFEST_BYTES:
        raise _work_error('report.yaml exceeds 64 KiB.')
    try:
        config = validate_analysis_manifest(manifest_text, expected_slug=slug)
    except ValueError as exc:
        raise _work_error(str(exc)) from None

    fmt = config.get('format', 'article')
    view = config.get('presentation_view', 'document')
    body_name = 'slides.yaml' if fmt == 'presentation' else 'content.md'
    body_path = f'reports/{slug}/{body_name}'
    if set(by_path) != {manifest_path, body_path}:
        raise _work_error(f'Analysis drafts accept only {manifest_path} and {body_path}.')

    body_text = by_path[body_path]
    body_limit = MAX_SLIDES_YAML_BYTES if fmt == 'presentation' else MAX_MARKDOWN_BYTES
    if len(body_text.encode('utf-8')) > body_limit:
        raise _work_error(f'{body_name} exceeds its 512 KiB size limit.')

    slides_doc = None
    if fmt == 'presentation':
        try:
            slides_doc = validate_slides_document(parse_bounded_yaml(body_text, max_bytes=MAX_SLIDES_YAML_BYTES), max_slides=64)
        except ValueError as exc:
            raise _work_error(str(exc)) from None

    if len(captures) > MAX_CAPTURES:
        raise _work_error(f'Analysis documents support at most {MAX_CAPTURES} attached captures.')
    captures_by_stem: dict[str, dict] = {}
    seen_folded: set[str] = set()
    materialized_capture_bytes = 0
    for raw_cap in captures:
        info = _normalize_capture_entry(raw_cap)
        stem = info['stem']
        if stem.casefold() in seen_folded:
            raise _work_error(f'Capture stem collision for {stem}.')
        seen_folded.add(stem.casefold())
        captures_by_stem[stem] = info
        materialized_capture_bytes += info['png_byte_count'] + info['sidecar_byte_count']

    ordered_refs, used_stems = extract_document_image_refs(
        fmt,
        body_text,
        slides_doc=slides_doc,
        view=view,
        known_evidence=captures_by_stem,
    )
    unused = set(captures_by_stem) - used_stems
    if unused:
        raise _work_error('Every selected capture must be referenced in the analysis (' + ', '.join(sorted(unused)) + ').')

    total_text_bytes = sum(len(text.encode('utf-8')) for text in by_path.values())
    if total_text_bytes + materialized_capture_bytes > MAX_MATERIALIZED_SOURCE_BYTES:
        raise _work_error('Total materialized analysis source and captures exceed 2 MiB.')

    return {
        'slug': slug,
        'config': config,
        'format': fmt,
        'view': view,
        'title': config.get('name') or slug,
        'manifest_path': manifest_path,
        'body_path': body_path,
        'stems': list(captures_by_stem),
        'used_stems': ordered_refs,
    }


def document_binding(files, *, captures=()) -> str:
    """Compute a deterministic cryptographic digest over files and bound capture binaries/sidecars."""
    from .work import digest

    normalized_files = sorted(
        [(item['path'], item['content']) for item in files],
        key=lambda pair: pair[0],
    )
    capture_entries = []
    for raw_cap in captures:
        info = _normalize_capture_entry(raw_cap)
        capture_entries.append([info['stem'], info['png_sha256'], info['sidecar_sha256']])
    capture_entries.sort(key=lambda row: row[0])
    return digest({'kind': 'analysis_document_v1', 'files': normalized_files, 'captures': capture_entries})
