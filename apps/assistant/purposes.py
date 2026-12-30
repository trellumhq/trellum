"""Immutable conversation authority, independent of provider and browser state.

NULL is deliberately legacy, never inferred from a transcript or scope. Old
clients can inspect their historical conversations; they cannot opt those
conversations into a new purpose or acquire private authoring authority.
"""
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.db.models import Q

from apps.core.http import json_body

WORKSPACE, REPORT_QA, PORTAL, LEGACY = 'workspace', 'report_qa', 'portal', 'legacy'
NEW_PURPOSES = (WORKSPACE, REPORT_QA, PORTAL)


def requested(request):
    values = [request.GET.get('purpose'), request.headers.get('X-Trellum-Chat-Purpose')]
    if request.method in ('POST', 'DELETE'):
        values.append(json_body(request).get('purpose'))
    supplied = [v for v in values if v is not None]
    if any(type(v) is not str or v not in (*NEW_PURPOSES, LEGACY) for v in supplied):
        raise Http404
    if len(set(supplied)) > 1:
        raise Http404
    return supplied[0] if supplied else LEGACY


def partition(rows, purpose):
    return rows.filter(purpose__isnull=True) if purpose == LEGACY else rows.filter(purpose=purpose)


def effective(session):
    return session.purpose or LEGACY


def require_workspace(session):
    from .models import AssistantSession
    if not AssistantSession.objects.filter(pk=session.pk, purpose=WORKSPACE,
            scope='full', report_id__isnull=True, user_id=session.user_id,
            org_id=session.org_id, studio_id=session.studio_id).exists():
        raise PermissionDenied('Start an explicit workspace conversation to create private work.')


def private_rows(rows):
    # Legacy source/receipts remain inspectable. No mutation is admitted here.
    return rows.filter(Q(purpose=WORKSPACE) | Q(purpose__isnull=True))


def tool_allowed(toolbox, schema):
    session = toolbox.session
    if session is None:  # Preserve non-chat internal/MCP callers' contracts.
        return True
    purpose = effective(session)
    name = schema.get('name')
    report_reads = {'list_reports', 'get_report_details', 'query_report_data',
                    'list_metrics', 'get_metric_definition', 'query_metric'}
    from .authoring_tools import AUTHORING_NAMES
    from .source_tools import SOURCE_NAMES
    if purpose == WORKSPACE:
        if name == "compare_source_periods":
            from .source_tools import period_comparison_available
            return period_comparison_available(toolbox)
        if getattr(toolbox, "workspace_source_first", False) and name in report_reads:
            return False
        return name in report_reads | AUTHORING_NAMES | SOURCE_NAMES | {'read_doc', 'find_context', 'read_context', 'render_chart', 'ask_clarification'}
    if purpose == PORTAL:
        return name in report_reads | {
            'read_doc', 'find_context', 'read_context', 'render_chart', 'ask_clarification', 'list_alerts', 'get_alert', 'check_repo_changes',
            'configure_data_source', 'test_data_source', 'run_report',
            'publish_repo_changes', 'create_alert', 'update_alert',
        }
    # Unknown purposes and future tools acquire no implicit authority.
    return purpose in (LEGACY, REPORT_QA) and name in (report_reads | {'render_chart', 'ask_clarification'})


def check_toolbox(toolbox):
    """Fence stale/cross-actor session objects at every dispatch boundary."""
    from .models import AssistantSession
    session = toolbox.session
    if session is None:
        return
    if not AssistantSession.objects.filter(pk=session.pk, purpose=session.purpose,
            user_id=getattr(toolbox.actor, 'pk', None), org_id=toolbox.studio.org_id,
            studio_id=toolbox.studio.pk, scope=toolbox.scope,
            report_id=toolbox.report_id).exists():
        raise PermissionDenied('Conversation authority changed.')
