"""Full-studio Chat surface and private, metadata-only conversation history."""
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.assistant.models import AssistantSession, SourceQuery, AgentRun
from apps.assistant.native_frame import frame_policy, layout_asset
from apps.assistant.views import _session_only
from apps.core import roles
from apps.core.permissions import require_studio_role


def _require_full(request):
    if not request.org_roles.has_full_studio_visibility(request.studio):
        raise Http404


@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def workspace(request, org_slug, studio_slug):
    _require_full(request)
    from apps.core.request_access import actor_studio_access
    from apps.studios.repository_readiness import repository_ready

    role = actor_studio_access(request.user, request.studio).role
    author = roles.at_least(role, roles.DEVELOPER)
    ready = author and repository_ready(request.studio)
    response = render(request, "assistant/workspace.html", {
        "assistant_workspace": True, "native_frame_layout": layout_asset(),
        "regeneration_author": ready,
        "repository_required": author and not ready,
        "can_configure_repository": roles.at_least(role, roles.ADMIN),
    })
    # srcdoc inherits enforced parent CSP. Authorize only the fixed installed
    # native asset hashes on this workspace; global portal/report policies keep
    # their existing definitions and the frame adds its stricter document CSP.
    from .preview_process import installation, PreviewUnavailable
    try:
        installed = installation()
    except PreviewUnavailable:
        installed = None
    if installed:
        frame_policy(response, tuple(dict.fromkeys((*installed.scripts, *installed.document_scripts))))
    response["Cache-Control"] = "private, no-store"
    return response


@require_studio_role(roles.VIEWER)
@require_GET
@_session_only
def history(request, org_slug, studio_slug):
    _require_full(request)
    from .purposes import requested
    # This surface always names workspace history. Other purposes have their
    # own bounded /sessions listing and never share the authoring transcript list.
    if requested(request) != 'workspace':
        raise Http404
    # Do not load state, usage, or related model instances for a history row.
    rows = AssistantSession.objects.filter(
        user=request.user, org=request.org, studio=request.studio,
        scope=AssistantSession.SCOPE_FULL, purpose="workspace",
    )
    query = request.GET.get("q", "").strip()
    if len(query) > 200 or "\x00" in query:
        response = JsonResponse({"error": "Search must be at most 200 characters."}, status=400)
    else:
        if query:
            rows = rows.filter(title__icontains=query)
        now = timezone.now()
        rows = rows.annotate(
            _active_query=Exists(SourceQuery.objects.filter(
                session_id=OuterRef("pk"), state__in=SourceQuery.ACTIVE_STATES, finished_at__isnull=True)),
            _active_run=Exists(AgentRun.objects.filter(
                session_id=OuterRef("pk"), state__in=(AgentRun.ACCEPTED, AgentRun.RUNNING), finished_at__isnull=True)),
        ).order_by("-updated_at", "-pk").values(
            "id", "title", "scope", "report__slug", "updated_at", "in_flight_until", "_active_query", "_active_run",
        )
        raw_page = request.GET.get("page", "1")
        page = Paginator(rows, 25).get_page(raw_page if len(raw_page) <= 10 else "1")
        sessions = [
            {"id": row["id"], "title": row["title"][:200], "scope": row["scope"], "purpose": "workspace",
             "report": row["report__slug"], "updated_at": row["updated_at"].isoformat(),
             "working": bool((row["in_flight_until"] and row["in_flight_until"] > now)
                             or row["_active_query"] or row["_active_run"])}
            for row in page.object_list
        ]
        response = JsonResponse({
            "sessions": sessions, "page": page.number, "num_pages": page.paginator.num_pages,
            "has_next": page.has_next(), "has_previous": page.has_previous(),
        })
    response["Cache-Control"] = "private, no-store"
    return response
