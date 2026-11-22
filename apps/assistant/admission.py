"""Atomic stored-chat admission. Receipts live on counted conversations only."""
from copy import copy
import hashlib
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.urls import reverse

from apps.core.report_access import can_view_report
from apps.core.request_access import actor_studio_access
from apps.orgs.models import Organization
from apps.studios.models import Studio
from .models import AssistantSession

DEFAULT_CHAT_LIMIT = 200
MAX_CHAT_LIMIT = 10000


class ChatLimitReached(ValueError):
    def __init__(self, count, cap, org_slug):
        self.payload = {'code': 'chat_limit_reached',
            'error': 'Your stored chat limit is reached. Manage your chats to make room; existing chats remain available.',
            'count': count, 'cap': cap,
            'manage_url': reverse('org-my-chats', kwargs={'org_slug': org_slug})}

    def response(self):
        response = JsonResponse(self.payload, status=409)
        response['Cache-Control'] = 'private, no-store'
        return response


def effective_cap(org):
    return org.chat_limit if org.chat_limit is not None else DEFAULT_CHAT_LIMIT


def request_key(request):
    """Optional for old clients; current clients keep one key until reconciled."""
    value = request.headers.get('Idempotency-Key')
    if value is not None and (not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', value)):
        raise ValueError('Use a 16–80 character chat creation key.')
    return value


@transaction.atomic
def admit(request, *, key=None, **values):
    """Recheck identity/access and serialize all purposes and studios per org.

    Policy saves lock the same organization row. No pending receipt rows,
    provider calls, or late transcript/state truncation occur here. Replays
    still require current authority and cannot opt into another purpose.
    """
    from .work import lock_scope
    lock_scope()
    org = Organization.objects.select_for_update().filter(pk=request.org.pk, is_active=True).first()
    actor = get_user_model().objects.filter(pk=request.user.pk, is_active=True).first()
    studio = Studio.objects.select_related('org').filter(pk=request.studio.pk, org=org).first() if org else None
    if actor is None or studio is None:
        raise PermissionDenied('Chat access changed.')
    access = actor_studio_access(actor, studio, org=org)
    if not access.role or getattr(request, 'api_key', None) is not None:
        raise PermissionDenied('Chat access changed.')
    fresh_request = copy(request)
    fresh_request.user = actor
    fresh_request.org = org
    fresh_request.studio = studio
    fresh_request._bi_request_org_access = {}
    fresh_request._bi_effective_roles = {}
    report = values.get('report')
    if values.get('scope') == 'report' or report is not None:
        from apps.reports.models import Report
        report = Report.objects.filter(pk=getattr(report, 'pk', None), studio=studio, present_in_scan=True).first()
        if report is None or not can_view_report(actor, report, request=fresh_request):
            raise PermissionDenied('Report access changed.')
        if values.get('purpose') == 'report_qa' and report.kind != 'report':
            raise PermissionDenied('Report access changed.')
        values['report'] = report
    if values.get('scope', 'full') == 'full' and not access.full:
        raise PermissionDenied('Chat access changed.')
    receipt = None
    if key:
        identity = [org.pk, actor.pk, key]
        receipt = hashlib.sha256(repr(identity).encode()).hexdigest()
        existing = AssistantSession.objects.filter(creation_key=receipt, org=org, user=actor).first()
        if existing:
            if (existing.studio_id, existing.purpose, existing.scope, existing.report_id) != (
                    studio.pk, values.get('purpose'), values.get('scope', 'full'), getattr(report, 'pk', None)):
                raise ValueError('This creation key was already used for another chat scope.')
            from .source_tools import check_history
            check_history(existing, actor=actor, studio=studio)
            return existing, False
    count = AssistantSession.objects.filter(org=org, user=actor).count()
    cap = effective_cap(org)
    if count >= cap:
        raise ChatLimitReached(count, cap, org.slug)
    return AssistantSession.objects.create(org=org, user=actor, studio=studio, creation_key=receipt, **values), True
