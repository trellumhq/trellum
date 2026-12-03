"""Git-authored Markdown articles rendered through the report component shell."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import yaml
from markdown_it import MarkdownIt

from trellum.analysis_capture import (
    MAX_IMAGE_BYTES,
    confined_file,
    read_bounded,
    safe_name,
    validate_png,
    validate_source,
)
from trellum.assets import load_css
from trellum.components.base import Component
from trellum.report import BaseReport


@dataclass
class Article(Component):
    markup: str
    _component_type = "article"

    def render_html(self, ctx) -> str:
        return f'<article class="fw-article" id="{ctx.next_id()}">{self.markup}</article>'

    @classmethod
    def css(cls) -> str:
        return load_css("components/article.css")


@dataclass
class Presentation(Component):
    markup: str
    view: str = "document"
    _component_type = "presentation"

    def render_html(self, ctx) -> str:
        view = ' data-presentation-view="slides"' if self.view == "slides" else ""
        return f'<article class="fw-presentation"{view} id="{ctx.next_id()}">{self.markup}</article>'

    @classmethod
    def css(cls) -> str:
        return Article.css() + "\n" + load_css("components/presentation.css")


def _plain_text(tokens) -> str:
    return "".join(token.content for token in tokens or []
                   if token.type in ("text", "code_inline", "image"))


def _caption(source: dict) -> str:
    parts = []
    if source.get("user_supplied") is True:
        parts.append("Imported · user supplied")
    for label, title, identity in (("Report", "report_name", "report_slug"),
                                   ("Component", "component_title", "component_id")):
        value = source.get(title) or source.get(identity)
        if value:
            parts.append(f"{label}: {html.escape(value)}")
    for label, key in (("Captured", "captured_at"), ("Source built", "source_built_at")):
        if source.get(key):
            parts.append(f"{label}: {html.escape(_caption_time(source[key]))}")
    filter_text = _caption_filters(source["filters"]) if source.get("filters") else ""
    if filter_text:
        parts.append(f"Filters: {html.escape(filter_text)}")
    if source.get("url"):
        parts.append(f'<a href="{html.escape(source["url"], quote=True)}" '
                     'rel="noopener noreferrer">Source report</a>')
    return '<span class="fw-evidence-caption">' + " · ".join(parts) + "</span>"


def _caption_time(value: str) -> str:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    offset = timestamp.strftime("%z")
    zone = "UTC" if offset == "+0000" else f"UTC{offset[:3]}:{offset[3:]}"
    return f"{timestamp.day} {timestamp:%b %Y, %H:%M} {zone}"


def _filter_value(value) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(", ", ": "))


def _standard_filter(state: dict) -> str:
    column = state["column"].replace("_", " ")
    mode, value, flag = state["mode"], state["value"], state.get("flagValue")
    if mode == "equals":
        text = "all values" if value == "__all__" else f"equals {_filter_value(value)}"
    elif mode == "in" and isinstance(value, list):
        text = "is one of " + ", ".join(_filter_value(item) for item in value) if value else "all values"
    elif mode in ("range", "numrange") and isinstance(value, dict) and set(value) <= {"min", "max"}:
        minimum, maximum = value.get("min"), value.get("max")
        if minimum is not None and maximum is not None:
            text = f"from {_filter_value(minimum)} to {_filter_value(maximum)}"
        elif minimum is not None:
            text = f"from {_filter_value(minimum)}"
        elif maximum is not None:
            text = f"up to {_filter_value(maximum)}"
        else:
            text = "all values"
    elif mode == "flag" and value in ("only", "exclude") and flag is not None:
        text = f"{'only' if value == 'only' else 'excludes'} {_filter_value(flag)}"
        flag = None  # Already represented by the readable operator.
    else:
        text = f"{mode}: {_filter_value(value)}"
    if flag is not None:
        text += f" (flag: {_filter_value(flag)})"
    return f"{column} {text}"


def _caption_filters(filters: dict) -> str:
    labels = []
    for dataset, entries in filters.items():
        if isinstance(entries, dict):
            if not entries:
                continue
            states = list(entries.values())
            if all(isinstance(state, dict) and {"column", "mode", "value"} <= set(state)
                   and set(state) <= {"column", "mode", "value", "flagValue"}
                   and isinstance(state["column"], str) and isinstance(state["mode"], str)
                   for state in states):
                labels.append(f"{dataset}: " + "; ".join(_standard_filter(state) for state in states))
                continue
        labels.append(f"{dataset}: {_filter_value(entries)}")
    return "; ".join(labels)


def _link_allowed(url: str) -> bool:
    parts = urlsplit(url)
    return (not any(ord(c) < 32 or c == "\\" for c in url)
            and not url.startswith("//")
            and parts.scheme.lower() in ("", "http", "https", "mailto"))


def _install_safe_links(parser: MarkdownIt, *, allow_external_links: bool) -> None:
    if allow_external_links:
        return
    original_link_open = parser.renderer.rules.get("link_open")

    def link_open(tokens, index, options, env):
        token = tokens[index]
        href = token.attrGet("href") or ""
        if not href.startswith("#"):
            token.attrSet("rel", "noopener noreferrer")
            token.attrSet("data-fw-external-link", "1")
        if original_link_open is not None:
            return original_link_open(tokens, index, options, env)
        return parser.renderer.renderToken(tokens, index, options, env)

    parser.renderer.rules["link_open"] = link_open


def render_article_markdown(
    content: str,
    *,
    resolve_asset,
    allow_enlarge_link: bool = True,
    allow_external_links: bool = True,
) -> str:
    parser = MarkdownIt("commonmark", {"html": False}).enable("table")
    parser.validateLink = _link_allowed
    _install_safe_links(parser, allow_external_links=allow_external_links)
    tokens = parser.parse(content)
    toc, used, assets = [], set(), {}
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            title = _plain_text(tokens[index + 1].children)
            base = re.sub(r"[^\w-]+", "-", title.lower(), flags=re.UNICODE).strip("-") or "section"
            anchor, suffix = f"article-{base}", 2
            while anchor in used:
                anchor, suffix = f"article-{base}-{suffix}", suffix + 1
            used.add(anchor)
            token.attrSet("id", anchor)
            toc.append(f'<li class="fw-toc-{token.tag}"><a href="#{anchor}">'
                       f'{html.escape(title)}</a></li>')
    counters = {"passage": 0, "evidence": 0}
    _assign_review_targets(tokens, "article", used, counters)
    for token in tokens:
        _prepare_images(token.children or [], assets, resolve_asset)
    parser.renderer.rules["image"] = _image_renderer(parser, assets, allow_enlarge_link=allow_enlarge_link)
    markup = parser.renderer.render(tokens, parser.options, {})
    nav = '<nav class="fw-article-toc" aria-label="Contents"><strong>Contents</strong><ol>'
    return (nav + "".join(toc) + "</ol></nav>" if toc else "") + markup


def _dir_asset_resolver(root: Path, disk_assets: dict):
    def resolve(url: str):
        relative = _prepare_asset(url, root, disk_assets)
        _, source, _ = disk_assets[relative]
        return relative, None, source

    return resolve


def _article_markdown(root: Path, output: Path) -> str:
    content = confined_file(root, "content.md").read_text(encoding="utf-8")
    disk_assets = {}
    markup = render_article_markdown(content, resolve_asset=_dir_asset_resolver(root, disk_assets))
    _copy_assets(output, disk_assets)
    return markup


def _copy_assets(output: Path, assets: dict) -> None:
    # Only validated bytes are copied; metadata is also a published artifact.
    for relative, (raw, source, metadata_raw) in assets.items():
        destination = output / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        if source is not None:
            destination.with_suffix(".json").write_bytes(metadata_raw)


def _prepare_asset(url: str, root: Path, assets: dict) -> str:
    if urlsplit(url).scheme or url.startswith("//"):
        raise ValueError("Analysis images must be local PNG evidence")
    relative = unquote(url)
    path = confined_file(root, relative)
    if Path(relative).suffix.lower() != ".png":
        raise ValueError("Analysis images must be PNG evidence")
    raw = read_bounded(path, MAX_IMAGE_BYTES)
    validate_png(raw)
    source, metadata_raw = None, b""
    metadata_relative = Path(relative).with_suffix(".json").as_posix()
    if (root / metadata_relative).exists() or (root / metadata_relative).is_symlink():
        metadata = confined_file(root, metadata_relative)
        metadata_raw = read_bounded(metadata, 1024 * 1024)
        source = validate_source(json.loads(metadata_raw))
    assets[relative] = (raw, source, metadata_raw)
    return relative


def _prepare_images(tokens, assets: dict, resolve_asset) -> None:
    for token in tokens:
        if token.type == "image":
            url = token.attrGet("src") or ""
            key, rendered_src, source = resolve_asset(url)
            if rendered_src is not None:
                token.attrSet("src", rendered_src)
            token.meta["asset"] = key
            assets[key] = source
        _prepare_images(token.children or [], assets, resolve_asset)


def _assign_review_targets(tokens, prefix: str, used: set, counters: dict) -> None:
    """Give Markdown passages and evidence stable, collision-free review IDs."""
    for token in tokens:
        if token.type == "paragraph_open":
            counters["passage"] += 1
            _set_review_target(token, "Passage", f"{prefix}-passage-{counters['passage']}", used)
        elif token.type == "image":
            counters["evidence"] += 1
            _set_review_target(token, "Evidence", f"{prefix}-evidence-{counters['evidence']}", used)
            token.attrSet("data-fw-title", _plain_text(token.children) or token.content)
        _assign_review_targets(token.children or [], prefix, used, counters)


def _set_review_target(token, kind: str, base_id: str, used: set) -> None:
    identifier = _reserve_review_id(base_id, used)
    token.attrSet("id", identifier)
    token.attrSet("data-fw-kind", kind)


def _reserve_review_id(base_id: str, used: set) -> str:
    identifier, suffix = base_id, 2
    while identifier in used:
        identifier, suffix = f"{base_id}-{suffix}", suffix + 1
    used.add(identifier)
    return identifier


def _image_renderer(parser, assets, *, allow_enlarge_link: bool = True):
    original = parser.renderer.rules["image"]

    def render(tokens, index, options, env):
        token = tokens[index]
        image = original(tokens, index, options, env)
        source = assets[token.meta["asset"]]
        caption = _caption(source) if source is not None else ""
        if allow_enlarge_link:
            url = html.escape(token.attrGet("src") or "", quote=True)
            # Avoid nesting an anchor when the author already linked the image.
            linked = sum(t.type == "link_open" for t in tokens[:index]) > sum(
                t.type == "link_close" for t in tokens[:index])
            if not linked:
                image = f'<a href="{url}" target="_blank" rel="noopener" title="Enlarge image">{image}</a>'
        return f'<span class="fw-evidence">{image}{caption}</span>'

    return render


def validate_slides_document(document: object, *, max_slides: int = 64) -> list[dict]:
    if (not isinstance(document, dict) or set(document) != {"version", "slides"}
            or type(document.get("version")) is not int or document["version"] != 1):
        raise ValueError("slides.yaml requires version: 1 and slides only")
    slides = document["slides"]
    if not isinstance(slides, list) or not slides:
        raise ValueError("slides.yaml slides must be a non-empty ordered list")
    if len(slides) > max_slides:
        raise ValueError(f"slides.yaml supports at most {max_slides} slides")
    used = set()
    for index, slide in enumerate(slides, 1):
        label = f"Slide {index}"
        if not isinstance(slide, dict):
            raise ValueError(f"{label} must be a mapping")
        layout = slide.get("layout")
        if layout not in ("title", "text", "image", "image-text"):
            raise ValueError(f"{label} layout must be title, text, image or image-text")
        required = {"id", "layout", "title"}
        if layout in ("text", "image-text"):
            required.add("text")
        if layout in ("image", "image-text"):
            required.update(("image", "alt"))
        allowed = required | {"text"}
        if required - set(slide):
            raise ValueError(f"{label} requires {', '.join(sorted(required - set(slide)))}")
        if set(slide) - allowed:
            raise ValueError(f"{label} has unsupported fields: {', '.join(sorted(str(k) for k in set(slide) - allowed))}")
        for key in allowed & set(slide):
            if not isinstance(slide[key], str) or not slide[key].strip() or "\x00" in slide[key]:
                raise ValueError(f"{label} {key} must be a non-empty string")
            try:
                slide[key].encode("utf-8", errors="strict")
            except UnicodeError as exc:
                raise ValueError(f"{label} {key} must be valid UTF-8 text") from exc
        try:
            safe_name(slide["id"])
        except ValueError as exc:
            raise ValueError(f"{label} id: {exc}") from exc
        if slide["id"] in used:
            raise ValueError(f"Duplicate slide id: {slide['id']!r}")
        used.add(slide["id"])
    return slides


def _presentation_slides(root: Path) -> list[dict]:
    try:
        document = yaml.safe_load(read_bounded(confined_file(root, "slides.yaml"), 1024 * 1024))
    except yaml.YAMLError as exc:
        raise ValueError(f"slides.yaml must be valid YAML: {exc}") from exc
    return validate_slides_document(document, max_slides=1024)


def render_presentation_markup(
    slides: list[dict],
    *,
    resolve_asset,
    view: str = "document",
    allow_enlarge_link: bool = True,
    allow_external_links: bool = True,
) -> str:
    parser = MarkdownIt("commonmark", {"html": False}).enable("table")
    parser.validateLink = _link_allowed
    _install_safe_links(parser, allow_external_links=allow_external_links)
    assets, sections, links = {}, [], []
    parser.renderer.rules["image"] = _image_renderer(parser, assets, allow_enlarge_link=allow_enlarge_link)
    used = {f"slide-{slide['id']}" for slide in slides}
    used.update(f"slide-{slide['id']}-title" for slide in slides)
    for index, slide in enumerate(slides, 1):
        anchor = f"slide-{slide['id']}"
        title = html.escape(slide["title"])
        text = ""
        counters = {"passage": 0, "evidence": 0}
        if "text" in slide:
            tokens = parser.parse(slide["text"])
            _assign_review_targets(tokens, anchor, used, counters)
            for token in tokens:
                _prepare_images(token.children or [], assets, resolve_asset)
            text = '<div class="fw-slide-text">' + parser.renderer.render(tokens, parser.options, {}) + '</div>'
        evidence = ""
        if "image" in slide:
            try:
                key, rendered_src, source = resolve_asset(slide["image"])
                assets[key] = source
            except (OSError, ValueError) as exc:
                raise ValueError(f"Slide {slide['id']!r} image: {exc}") from exc
            image_url = html.escape(rendered_src if rendered_src is not None else quote(key, safe="/"), quote=True)
            alt = html.escape(slide["alt"], quote=True)
            caption = _caption(source) if source is not None else ""
            counters["evidence"] = counters.get("evidence", 0) + 1
            evidence_id = f"{anchor}-evidence-{counters['evidence']}"
            evidence_id = _reserve_review_id(evidence_id, used)
            img_html = (f'<img id="{html.escape(evidence_id, quote=True)}" '
                        f'data-fw-kind="Evidence" data-fw-title="{alt}" src="{image_url}" alt="{alt}">')
            if allow_enlarge_link:
                img_html = (f'<a href="{image_url}" target="_blank" '
                            f'rel="noopener" title="Enlarge image">{img_html}</a>')
            evidence = (f'<figure class="fw-slide-evidence">{img_html}'
                        + (f'<figcaption>{caption}</figcaption>' if caption else "") + '</figure>')
        number = (f'<span class="fw-slide-number" aria-hidden="true">{index:02} / {len(slides):02}</span>'
                  if view == "slides" else "")
        sections.append(f'<section class="fw-section fw-slide fw-slide--{slide["layout"]}" id="{anchor}" '
                        f'data-fw-section-title="{html.escape(slide["title"], quote=True)}" '
                        f'aria-labelledby="{anchor}-title">{number}<h2 id="{anchor}-title">{title}</h2>'
                        f'<div class="fw-slide-body">{text}{evidence}</div></section>')
        link_title = f'<span class="fw-slide-link-title">{title}</span>' if view == "slides" else title
        links.append(f'<li><a href="#{anchor}">{link_title}</a></li>')
    return ('<nav class="fw-presentation-toc" aria-label="Slides"><strong>Slides</strong><ol>'
            + "".join(links) + '</ol></nav>' + "".join(sections))


def _presentation_markup(root: Path, output: Path, view: str = "document") -> str:
    slides = _presentation_slides(root)
    disk_assets = {}
    markup = render_presentation_markup(slides, resolve_asset=_dir_asset_resolver(root, disk_assets), view=view)
    _copy_assets(output, disk_assets)
    return markup


class AnalysisReport(BaseReport):
    report_dir: str

    def generate(self, ctx) -> None:
        presentation = ctx.config.get("format", "article") == "presentation"
        view = ctx.config.get("presentation_view", "document")
        root, output = Path(self.report_dir), Path(ctx.output_dir)
        markup = _presentation_markup(root, output, view) if presentation else _article_markdown(root, output)
        author = ctx.config.get("author")
        if author:
            markup = f'<p class="fw-article-author">By {html.escape(author)}</p>' + markup
        title = html.escape(ctx.config.get("name", "Analysis"))
        markup = f'<h1 class="fw-article-title">{title}</h1>' + markup
        ctx.add_section("", [Presentation(markup, view) if presentation else Article(markup)])
        ctx.add_validation_check("analysis-content-safe", "pass",
                                 "Markdown and local PNG provenance validated",
                                 component="Presentation" if presentation else "Article")
        if presentation:
            ctx.add_validation_check("analysis-slides-valid", "pass",
                                     f"Version 1 slides, stable IDs, required fields and {view} view validated",
                                     component="Presentation")
