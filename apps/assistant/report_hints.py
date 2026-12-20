"""Bounded report calculation evidence for a workspace source-first question."""

import re
from contextlib import ExitStack

from django.db.models import Case, Exists, OuterRef, Q, TextField, Value, When
from django.db.models.functions import Cast, Left

from apps.core.report_access import (
    expiry_enforcement_block_reason,
    selected_report_access_block_reason,
    visible_reports,
)
from apps.reports.models import Report, ReportMetricClaim, SourceQuarantine
from apps.reports.quarantine import QuarantineBusy, held_report_sources

from . import report_calculations
from .authoring_access import remember, report_pin
from .purposes import WORKSPACE
from .repository_context import QUERY_STOP_WORDS, available, encoded
from .source_tools import excludes_reports
from .work import digest

_MAX_CANDIDATES = 25
_MAX_HINTS = 4
_MAX_TERMS = 8
_MAX_BYTES = 8192
_MAX_CALCULATIONS = 4
_TOKEN = re.compile(r"(?<![^\W_])[^\W\d_][^\W_]{2,31}(?![^\W_])")
_SKIP_WORDS = QUERY_STOP_WORDS | {'today', 'yesterday', 'tomorrow', 'trending'}


def _tokens(text):
    return _TOKEN.findall(text.casefold())


def _eligible_reports(box):
    quarantined = SourceQuarantine.objects.filter(studio_identity=box.studio.pk, slug=OuterRef('slug'))
    rows = Report.objects.filter(
        studio=box.studio, present_in_scan=True, kind=Report.KIND_REPORT, disabled=False,
        native_artifact__isnull=True,
        slug__regex=r'^[a-zA-Z0-9][a-zA-Z0-9_-]*$',
    ).filter(~Exists(quarantined))
    if expiry_enforcement_block_reason():
        rows = rows.filter(expires_at__isnull=True)
    if selected_report_access_block_reason():
        rows = rows.exclude(audience=Report.AUDIENCE_PRIVATE)
    return visible_reports(box.actor, rows)


def _candidates(rows, tokens):
    rows = rows.alias(short_description=Left('description', 1024), tags_text=Left(Cast('tags', TextField()), 1024))
    claims = ReportMetricClaim.objects.filter(summary__report_id=OuterRef('pk'))
    title_score, other_score = Value(0), Value(0)
    for token in tokens:
        pattern = rf'(^|\W|_){re.escape(token)}(\W|_|$)'
        title = Q(name__iregex=pattern) | Q(slug__iregex=pattern)
        metadata = Q(short_description__iregex=pattern) | Q(category__iregex=pattern) | Q(tags_text__iregex=pattern)
        claim = Exists(claims.filter(metric_name__iregex=pattern))
        title_score += Case(When(title, then=Value(1)), default=Value(0))
        other_score += Case(When(claim, then=Value(2)), When(metadata, then=Value(1)), default=Value(0))
    return rows.annotate(title_score=title_score, other_score=other_score).order_by(
        '-title_score', '-other_score', 'slug', 'pk',
    ).only('pk', 'studio_id', 'slug', 'name', 'first_seen_at')[:_MAX_CANDIDATES]


def _files(fd, slug, terms):
    root = f'reports/{slug}'
    paths = [f'{root}/report.yaml', f'{root}/queries.py']
    if fd is None:
        return paths, [], 0
    try:
        with report_calculations.directory(slug, parent=fd) as report_fd:
            try:
                config = report_calculations.manifest(report_fd, slug)
            except FileNotFoundError:
                # A partially materialized report cannot identify the files beneath it.
                return [], [], 0
            snippets = []
            for filename in ('queries.py', 'generator.py'):
                path = f'{root}/{filename}'
                for name, line, text in report_calculations.calculations(report_fd, filename):
                    matches = terms.intersection(_tokens(name + ' ' + text))
                    if matches:
                        snippets.append((len(matches), {'path': path, 'line': line, 'text': text}))
            ranked = sorted(snippets, key=lambda match: (-match[0], match[1]['path'], match[1]['line']))
            if not ranked:
                return [paths[0]], [], 0
            snippets = [item for _, item in ranked[:_MAX_CALCULATIONS]]
            if config:
                line, text = config
                snippets = [*snippets[:_MAX_CALCULATIONS - 1], {'path': paths[0], 'line': line, 'text': text}]
            return list(dict.fromkeys([paths[0], *(item['path'] for item in snippets)])), snippets, ranked[0][0]
    except FileNotFoundError:
        return paths, [], 0
    except (OSError, ValueError, RecursionError):
        # An invalid manifest or unsafe directory cannot identify report source.
        return [], [], 0


def _rank(box, rows, terms):
    blocked = held_report_sources(box.studio, (row.slug for row in rows))
    with ExitStack() as stack:
        try:
            project_fd = stack.enter_context(report_calculations.directory(box.project_root))
            reports_fd = stack.enter_context(report_calculations.directory('reports', parent=project_fd))
        except FileNotFoundError:
            reports_fd = None
        except OSError:
            return []
        matches = []
        for row in rows:
            if row.slug in blocked:
                continue
            paths, calculations, source_score = _files(reports_fd, row.slug, terms)
            if not (source_score or row.title_score or row.other_score):
                continue
            hint = {'title': row.name or row.slug, 'slug': row.slug, 'paths': paths}
            if calculations:
                hint['calculations'] = calculations
            score = (-source_score, -row.title_score, -row.other_score, row.slug)
            matches.append((score, row, hint))
        return sorted(matches, key=lambda match: match[0])


def _fits(hints):
    # Account for the escaping used by the <data> prompt wrapper, too.
    payload = encoded(hints).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return len(payload) <= _MAX_BYTES


def report_hints(box, question):
    """Offer existing calculations as evidence before a model selects its source SQL."""
    if (
        not isinstance(question, str)
        or not box.session
        or box.session.purpose != WORKSPACE
        or not getattr(box, 'workspace_source_first', False)
        or getattr(box, 'attached_source_id', None)
        or getattr(box, 'context_refs', None)
        or excludes_reports(question[:4096])
    ):
        return []

    tokens = [word for word in dict.fromkeys(_tokens(question[:4096])) if word not in _SKIP_WORDS][:_MAX_TERMS]
    if not tokens or not available(box):
        return []

    try:
        candidates = list(_candidates(_eligible_reports(box), tokens))
        if not candidates:
            return []
        matches = _rank(box, candidates, set(tokens))
        if not matches or not available(box):
            return []
        blocked = held_report_sources(box.studio, (row.slug for _, row, _ in matches))
    except QuarantineBusy:
        return []

    current = dict(_eligible_reports(box).filter(pk__in=[row.pk for _, row, _ in matches]).values_list('pk', 'slug'))
    hints, pins = [], []
    for _, row, hint in matches:
        if current.get(row.pk) != row.slug or row.slug in blocked:
            continue
        if not _fits([*hints, hint]):
            # Keep complete calculations including their filters, or omit them.
            calculations = hint.pop('calculations', [])
            for item in calculations:
                batch = [*hint.get('calculations', []), item]
                if _fits([*hints, dict(hint, calculations=batch)]):
                    hint['calculations'] = batch
            if not _fits([*hints, hint]):
                continue
        hints.append(hint)
        pins.append(report_pin(row, source=True))
        if len(hints) == _MAX_HINTS:
            break
    if pins:
        remember(box, [*pins, {'id': 'studio-source', 'policy': digest([box.studio.pk, box.studio.org_id])}])
    return hints
