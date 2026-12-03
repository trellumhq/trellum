"""Owned metadata and reviewed erasure, without granting transcript access."""
from copy import copy
import hashlib
from time import monotonic

from django.contrib import messages
from django.core import signing
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Case, CharField, Exists, OuterRef, Q, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core import roles
from apps.core.audit import audit
from apps.core.permissions import require_org_role
from apps.core.report_access import visible_reports
from apps.core.request_access import request_org_access
from .admission import effective_cap
from .models import AssistantSession
from .views import _session_only
from .work import KeptWorkError, lock_scope
from .work_models import PrivateWork


def metadata(request):
    # SQL permission subqueries redact inaccessible titles *before* search and
    # pagination. No state/source/report title is selected for management.
    from apps.core.shell_scope import studio_choices
    from apps.reports.models import Report
    from .run_models import AgentExecutionReservation, AgentRun
    from .preview_models import PreviewReservation, PreviewPreparation
    from .document_models import DocumentPreviewPreparation, WorkspaceCapture
    from .source_models import SourceExecutionReservation, SourceQuery
    from .publication_operation_models import PublicationOperation
    from .native_activation_models import NativeActivationOperation
    from .publisher_models import PublicationSlot
    from .remote_verify_models import RemoteVerification, RemoteVerificationSlot
    from .review_preparation_models import ReviewPreparation

    fresh = copy(request)
    fresh._bi_effective_roles = {}
    full = studio_choices(fresh, request.org).filter(shell_full=True).order_by().values('pk')
    reports = visible_reports(request.user, Report.objects.filter(studio__org=request.org,
        present_in_scan=True), request=request).order_by().values('pk')
    readable = (Q(scope='full', studio_id__in=full) |
        Q(scope='report', report_id__in=reports))
    work = PrivateWork.objects.filter(session_id=OuterRef('pk'))
    # Protected provenance cannot be authorized from a title alone. Be
    # conservative without loading transcripts or running per-chat ACL reads:
    # legacy and content-bearing dependency histories use a generic label.
    safe_title = (readable & Q(purpose__isnull=False) &
        (Q(authoring_context__isnull=True) | Q(authoring_context__pins=[], authoring_context__blocked='')) &
        ~Exists(work) & ~Exists(SourceQuery.objects.filter(session_id=OuterRef('pk'))))
    active = Q(turn_token__isnull=False) | Q(in_flight_until__isnull=False)
    rows = AssistantSession.objects.filter(org=request.org, user=request.user).annotate(
        owned_title=Case(When(safe_title, then='title'), When(readable, then=Value('Private chat · protected context')), default=Value('Retained chat · access unavailable'), output_field=CharField()),
        readable=Case(When(readable, then=Value(True)), default=Value(False)),
        kept=Exists(work.filter(kept_revision__isnull=False)),
        reserved_run=Exists(AgentExecutionReservation.objects.filter(conversation_id=OuterRef('pk'))),
        reserved_preview=Exists(PreviewReservation.objects.filter(conversation_id=OuterRef('pk'))),
        reserved_source=Exists(SourceQuery.objects.filter(session_id=OuterRef('pk'), pk__in=SourceExecutionReservation.objects.values('pk'))),
        active_source=Exists(SourceQuery.objects.filter(session_id=OuterRef('pk'), state__in=('accepted', 'running', 'unconfirmed'))),
        active_verification=Exists(RemoteVerification.objects.filter(work__session_id=OuterRef('pk')).filter(Q(state__in=('pending', 'running')) | Q(pk__in=RemoteVerificationSlot.objects.values('verification')))),
        active_review=Exists(ReviewPreparation.objects.filter(work__session_id=OuterRef('pk'), state='pending')),
        active_run=Exists(AgentRun.objects.filter(session_id=OuterRef('pk'), state__in=('accepted', 'running', 'unconfirmed'))),
        active_preview=(
            Exists(PreviewPreparation.objects.filter(candidate__run__session_id=OuterRef('pk'), state__in=('accepted', 'running', 'unconfirmed')))
            | Exists(DocumentPreviewPreparation.objects.filter(revision__work__session_id=OuterRef('pk'), state__in=('accepted', 'running', 'unconfirmed')))
            | Exists(WorkspaceCapture.objects.filter(session_id=OuterRef('pk'), state__in=('accepted', 'running', 'unconfirmed')))
        ),
        active_publication=Exists(PublicationOperation.objects.filter(work__session_id=OuterRef('pk'), state__in=('queued', 'checking', 'publishing', 'unconfirmed'))),
        active_activation=Exists(NativeActivationOperation.objects.filter(output__review__work__session_id=OuterRef('pk'), state__in=('accepted', 'running', 'unconfirmed'))),
        reserved_publication=Exists(PublicationOperation.objects.filter(work__session_id=OuterRef('pk'), pk__in=PublicationSlot.objects.values('operation'))),
    ).annotate(active=Case(When(active | Q(reserved_run=True) | Q(reserved_preview=True) |
        Q(reserved_source=True) | Q(active_source=True) | Q(active_verification=True) | Q(active_review=True) | Q(active_run=True) | Q(active_preview=True) | Q(active_publication=True) |
        Q(active_activation=True) | Q(reserved_publication=True), then=Value(True)), default=Value(False)))
    return rows


def review_identity(session):
    # Private work has a bounded record budget. Never load encrypted content.
    kept = list(PrivateWork.objects.filter(session=session, kept_revision__isnull=False)
        .order_by('pk').values_list('pk', 'kept_revision_id', 'kept_preview_id')[:513])
    if len(kept) > 512:
        raise ValueError('Too much kept work for this review. Discard work individually first.')
    digest = hashlib.sha256(repr(kept).encode()).hexdigest()
    return {'id': session.pk, 'user': session.user_id, 'org': session.org_id,
        'updated': session.updated_at.isoformat(), 'kept': digest}, bool(kept)


@require_org_role(roles.ORG_MEMBER)
@require_http_methods(['GET'])
@_session_only
def index(request, org_slug):
    query = request.GET.get('q', '').strip()
    error = None
    rows = metadata(request)
    if len(query) > 200 or '\x00' in query:
        error = 'Search must be at most 200 characters.'
        rows = rows.none()
    elif query:
        rows = rows.filter(owned_title__icontains=query)
    page_raw = request.GET.get('page', '1')
    page = Paginator(rows.order_by('-updated_at', '-pk').values('id', 'owned_title', 'readable',
        'updated_at', 'kept', 'active'), 25).get_page(page_raw if len(page_raw) <= 10 else '1')
    count = AssistantSession.objects.filter(org=request.org, user=request.user).count()
    response = render(request, 'assistant/manage.html', {'page': page, 'query': query,
        'count': count, 'cap': effective_cap(request.org), 'error': error}, status=400 if error else 200)
    response['Cache-Control'] = 'private, no-store'
    return response


@require_org_role(roles.ORG_MEMBER)
@require_http_methods(['GET', 'POST'])
@_session_only
def delete(request, org_slug, session_id):
    # The same graph/materialization and SQL bounds apply to explicit erasure.
    # A timed-out transaction rolls back before any retained-content response.
    from .retention import MaintenanceDeadline, _budget, _limits
    try:
        with transaction.atomic(), _budget(monotonic() + 2):
            _limits()
            return _review_or_delete(request, org_slug, session_id)
    except (DatabaseError, MaintenanceDeadline):
        response = render(request, 'assistant/delete.html', {
            'chat': {'owned_title': 'Chat'}, 'review': '',
            'error': 'We could not confirm the current chat state. Return to My chats before trying again.',
        }, status=503)
        response['Cache-Control'] = 'private, no-store'
        return response


def _review_or_delete(request, org_slug, session_id):
    error, status = None, 200
    with transaction.atomic():
        lock_scope()
        # Recheck fresh actor/org membership; erasure grants no studio/content access.
        from django.contrib.auth import get_user_model
        from apps.orgs.models import Organization
        actor = get_user_model().objects.filter(pk=request.user.pk, is_active=True).first()
        org = Organization.objects.filter(pk=request.org.pk, is_active=True).first()
        fresh = copy(request)
        fresh.user = actor
        fresh._bi_request_org_access = {}
        if actor is None or org is None or not request_org_access(fresh, org).is_member:
            raise Http404
        session = get_object_or_404(AssistantSession.objects.select_for_update().defer('state', 'authoring_context'),
            pk=session_id, user=actor, org=org)
        original_id = session.pk
        try:
            identity, kept = review_identity(session)
            if request.method == 'POST':
                reviewed = signing.loads(request.POST.get('review', ''), salt='chat-delete', max_age=900)
                if reviewed != identity:
                    raise ValueError('This chat changed after review. Review its current state before deleting.')
                if request.POST.get('confirm') != 'delete':
                    raise ValueError('Confirm deletion before continuing.')
                discard = request.POST.get('discard_kept') == 'discard'
                if kept and not discard:
                    raise KeptWorkError('This chat contains kept work. Explicitly discard kept work to delete it.')
                from .retention import _graph_fits
                if not _graph_fits(session.pk, 512):
                    raise ValueError('This chat is too large for interactive deletion. Ask an organization admin for help. Nothing was deleted.')
                target = copy(session)
                with transaction.atomic():
                    if discard:
                        from .work import discard_owned_history
                        discard_owned_history(session, actor=actor)
                    session.delete()
                    if audit(request, 'assistant.session.delete', target=target, owned_history=True,
                            discarded_kept=bool(kept and discard)) is None:
                        raise DatabaseError('Deletion audit unavailable.')
                messages.success(request, 'Chat deleted. Published reports and independent operation records are preserved.')
                return redirect('org-my-chats', org_slug=org_slug)
        except (signing.BadSignature, ValueError, KeptWorkError) as exc:
            error, status = ('Review this chat again before deleting.' if isinstance(exc, signing.BadSignature) else str(exc)), 409
        except DatabaseError:
            error, status = 'The chat could not be deleted. Nothing was deleted.', 503
        row = metadata(request).filter(pk=original_id).values('id', 'owned_title', 'updated_at', 'kept', 'active').get()
        token = signing.dumps(identity, salt='chat-delete') if 'identity' in locals() else ''
    response = render(request, 'assistant/delete.html', {'chat': row, 'review': token, 'error': error}, status=status)
    response['Cache-Control'] = 'private, no-store'
    return response
