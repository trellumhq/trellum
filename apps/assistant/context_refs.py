"""Bounded server-issued context selectors; references never confer access."""
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import OuterRef, Subquery

from apps.core.choice_requests import inline_choices
from apps.core.report_access import visible_reports
from apps.core.request_access import actor_studio_access
from apps.reports.models import Report
from . import authoring_access, work
from .models import AssistantSession
from .purposes import WORKSPACE, REPORT_QA, LEGACY, effective

MAX_REFS = 8
DENIED = 'Context is unavailable or its revision changed.'
SALT = 'assistant.context.v1'


def validate(refs):
    if not isinstance(refs, list) or len(refs) > MAX_REFS:
        raise ValueError('Provide at most 8 context references.')
    for ref in refs:
        if (not isinstance(ref, dict) or not {'kind', 'id'} <= ref.keys()
                or ref.keys() - {'kind', 'id', 'revision'}
                or ref['kind'] not in ('report', 'source', 'work')
                or type(ref['id']) is not str or not 1 <= len(ref['id']) <= 512
                or 'revision' in ref and (type(ref['revision']) is not str or not 1 <= len(ref['revision']) <= 128)):
            raise ValueError('Each context reference needs a kind, opaque id and optional revision.')
    return refs


def _authority(*, studio, actor, session):
    current = AssistantSession.objects.defer("state").filter(pk=session.pk, user=actor, studio=studio,
        org_id=studio.org_id, purpose=session.purpose, scope=session.scope,
        report_id=session.report_id).first()
    from django.contrib.auth import get_user_model
    from apps.studios.models import Studio
    active = get_user_model().objects.filter(pk=actor.pk, is_active=True).exists()
    active_org = Studio.objects.filter(pk=studio.pk, org_id=studio.org_id, org__is_active=True).exists()
    facts = actor_studio_access(actor, studio)
    if (current is None or not active or not active_org
            or not facts.role or effective(current) == LEGACY):
        raise PermissionDenied(DENIED)
    if current.purpose == REPORT_QA:
        if not _reports(studio, actor, current).filter(pk=current.report_id).exists():
            raise PermissionDenied(DENIED)
    elif not facts.full:
        raise PermissionDenied(DENIED)
    return current


def _reports(studio, actor, session):
    rows = visible_reports(actor, Report.objects.filter(studio=studio,
        present_in_scan=True, kind=Report.KIND_REPORT))
    return rows.filter(pk=session.report_id) if session.purpose == REPORT_QA else rows


def _token(kind, pk, *, studio, actor, session):
    return signing.Signer(salt=SALT).sign_object([kind, str(pk), studio.pk, actor.pk, session.pk])


def _pk(ref, *, studio, actor, session):
    try:
        kind, pk, studio_id, actor_id, conversation = signing.Signer(salt=SALT).unsign_object(ref['id'])
        if (kind != ref['kind'] or studio_id != studio.pk or actor_id != actor.pk
                or conversation != session.pk):
            raise ValueError
        return pk
    except (signing.BadSignature, ValueError, TypeError):
        raise PermissionDenied(DENIED) from None


def _report_revision(row):
    return work.digest([row.pk, row.slug, *[value.isoformat() if value else None for value in
        (row.first_seen_at, row.last_built_at, row.data_expired_at)]])


def _report_item(row, **ctx):
    return dict(kind='report', id=_token('report', row.pk, **ctx),
        revision=_report_revision(row), label=row.name[:200] or row.slug[:200],
        report=row.slug, output_kind='report')


def _source_item(grant, **ctx):
    from .source_access import policy_fingerprint, validate_grant
    validate_grant(grant)
    return dict(kind='source', id=_token('source', grant.pk, **ctx),
        revision=policy_fingerprint(grant), label=grant.datasource.name[:200], source_id=grant.pk)


def _works(studio, actor, session):
    if session.purpose != WORKSPACE:
        raise PermissionDenied(DENIED)
    work.context(studio=studio, actor=actor, session=session)
    from .work_models import PrivateWork, WorkRevision
    latest = WorkRevision.objects.filter(work_id=OuterRef('pk')).order_by('-number')
    return PrivateWork.objects.filter(studio=studio, org_id=studio.org_id, user=actor, session=session).annotate(
        revision=Subquery(latest.values('pk')[:1]),
        output_kind=Subquery(latest.values('source_kind')[:1]),
        pins=Subquery(latest.values('provenance')[:1])).order_by('-created_at', '-pk')


def _work_items(rows, **ctx):
    pins = authoring_access.merge(*(row.pins or [] for row in rows), limit=500 * authoring_access.MAX_PINS)
    authoring_access.authorize(pins, limit=500 * authoring_access.MAX_PINS, **ctx)
    return [dict(kind='work', id=_token('work', row.pk, **ctx), revision=str(row.revision),
        label={'analysis': 'Analysis', 'analysis_document': 'Analysis draft', 'report': 'Report draft'}.get(row.output_kind, 'Source') + ' · ' + str(row.pk)[:8],
        output_kind=row.output_kind or 'source', work_id=str(row.pk)) for row in rows if row.revision]


def choices(*, kind, query, studio, actor, session):
    session = _authority(studio=studio, actor=actor, session=session)
    ctx = dict(studio=studio, actor=actor, session=session)
    if kind == 'report':
        from django.db.models import Q
        rows = _reports(**ctx).order_by('name', 'pk')
        if query:
            rows = rows.filter(Q(name__icontains=query) | Q(slug__icontains=query))
        sample, searchable = inline_choices(rows)
        items = [_report_item(row, **ctx) for row in sample]
    elif kind == 'source':
        if session.purpose == REPORT_QA:
            raise PermissionDenied(DENIED)
        from .source_access import grants_for
        rows = grants_for(studio, actor, session=session).filter(datasource__name__icontains=query)
        sample, searchable = inline_choices(rows)
        items = [_source_item(row, **ctx) for row in sample]
    elif kind == 'work':
        rows = _works(**ctx)
        if query:
            # Search finite server-owned labels/identity, never encrypted text.
            from django.db.models import Q
            term = 'report' if query.casefold() == 'report draft' else query
            rows = rows.filter(Q(output_kind__icontains=term) | Q(id__icontains=term))
        sample, searchable = inline_choices(rows)
        items = _work_items(sample, **ctx)
    else:
        raise ValueError('Unknown context kind.')
    return dict(results=items, selected=None, pagination={'more': False},
                searchable=searchable, truncated=searchable)


def resolve(refs, *, studio, actor, session):
    validate(refs)
    if not refs:
        return []
    session = _authority(studio=studio, actor=actor, session=session)
    ctx = dict(studio=studio, actor=actor, session=session)
    items = []
    for ref in refs:
        pk = _pk(ref, **ctx)
        try:
            if ref['kind'] == 'report':
                row = _reports(**ctx).filter(pk=pk).first()
                if row is None:
                    raise PermissionDenied(DENIED)
                item = _report_item(row, **ctx)
            elif ref['kind'] == 'source':
                if session.purpose == REPORT_QA:
                    raise PermissionDenied(DENIED)
                from .source_access import resolve_grant
                item = _source_item(resolve_grant(studio, actor, pk, session=session), **ctx)
            else:
                rows = list(_works(**ctx).filter(pk=pk))
                if not rows:
                    raise PermissionDenied(DENIED)
                item = _work_items(rows, **ctx)[0]
            if 'revision' in ref and ref['revision'] != item['revision']:
                raise PermissionDenied(DENIED)
            items.append(item)
        except (ValueError, TypeError, ValidationError, IndexError):
            raise PermissionDenied(DENIED) from None
    return items


def remember(toolbox, refs):
    """Record only server-resolved pins; never trust private text as evidence."""
    ctx = dict(studio=toolbox.studio, actor=toolbox.actor, session=toolbox.session)
    items = resolve(refs, **ctx)
    pins = []
    for item in items:
        pk = _pk(item, **ctx)
        if item['kind'] == 'report':
            pins.append(authoring_access.report_pin(_reports(**ctx).get(pk=pk)))
        elif item['kind'] == 'source':
            pins.append({'id': 'grant:' + str(pk), 'policy': item['revision']})
        else:
            pins.extend(_works(**ctx).get(pk=pk).pins or [])
    if pins:
        authoring_access.remember(toolbox, pins)


def advance_work(toolbox, work_id, previous_revision, new_revision):
    """Advance active turn work refs when this turn itself appends a revision."""
    session = getattr(toolbox, 'session', None)
    if session is None or toolbox.actor is None or toolbox.studio is None:
        return
    ctx = dict(studio=toolbox.studio, actor=toolbox.actor, session=session)
    work_id, prev, nxt = str(work_id), str(previous_revision), str(new_revision)
    live = getattr(toolbox, 'context_refs', None)
    stored = (session.state or {}).get('_turn_context_refs')
    seen = set()
    for refs in (live, stored):
        if not isinstance(refs, list) or id(refs) in seen:
            continue
        seen.add(id(refs))
        for ref in refs:
            if not isinstance(ref, dict) or ref.get('kind') != 'work' or ref.get('revision') != prev:
                continue
            try:
                if _pk(ref, **ctx) == work_id:
                    ref['revision'] = nxt
            except PermissionDenied:
                continue
