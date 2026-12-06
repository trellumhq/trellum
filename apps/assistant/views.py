"""AI assistant endpoints.

Two families of route:

* ``/api/assistant/widget.js`` and ``/api/assistant/available`` are instance-level.
  The bundle URL is a frozen contract — the framework's extensions block and
  every already-built report page reference it — so it must stay
  byte-identical in URL and self-contained in content.
* everything else is studio-scoped under
  ``/s/<org>/<studio>/api/assistant/`` and gated on studio viewer access, because
  the assistant reads that studio's built report output.

Sessions are private to the user who created them: another user's id is a
404, not a 403 (existence is not leaked).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from functools import wraps

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from apps.assistant import actions
from apps.assistant import budget as budget_mod
from apps.assistant import llm
from apps.assistant.storage import StorageError
from apps.assistant.models import AssistantSession, ProposedAction, infer_title
from apps.assistant.system_prompt import build_system_prompt
from apps.assistant.tools import AssistantToolbox
from apps.core import roles
from apps.core.audit import audit
from apps.core.http import json_body
from apps.core.permissions import require_studio_role
from apps.core.public_assets import public_asset
from apps.core.report_access import (
    can_view_report, raw_scope_reports, report_content_block_reason, visible_reports,
)
from apps.core.request_access import request_org_access

logger = logging.getLogger(__name__)

_WIDGET_LOCK = threading.Lock()
_WIDGET_CACHE: str | None = None

_STUDIO_PATH_RE = re.compile(r"^/s/([a-z0-9-]+)/([a-z0-9-]+)(?:/|$)")
_REPORT_PATH_RE = re.compile(r"/r/([A-Za-z0-9_-]+)/")


def _widget_bundle() -> str:
    """assistant.css + assistant.js as one self-injecting script (cached)."""
    global _WIDGET_CACHE
    with _WIDGET_LOCK:
        if _WIDGET_CACHE is None:
            static_dir = settings.BASE_DIR / "static"
            css = (static_dir / "assistant.css").read_text(encoding="utf-8")
            js = "\n".join(
                (static_dir / name).read_text(encoding="utf-8")
                for name in ("actions.js", "assistant-inline-charts.js", "assistant.js")
            )
            _WIDGET_CACHE = (
                "(function(){var s=document.createElement('style');"
                "s.textContent=" + json.dumps(css) + ";"
                "document.head.appendChild(s);})();\n" + js
            )
        return _WIDGET_CACHE


@public_asset
def widget_js(request):  # noqa: ARG001
    # No auth: static code; every API call it makes is auth-gated.
    return HttpResponse(_widget_bundle(), content_type="application/javascript")


# ── Availability ────────────────────────────────────────────────────────────

def _org_from_request(request):
    """Best-effort org for the instance-level availability probe.

    Priority: an explicit ``?org=`` slug, then the studio path in the
    referring page (report pages live at /s/<org>/<studio>/r/...), then the
    user's org when they belong to exactly one. Membership is always checked.
    """
    from apps.orgs.models import Organization, OrgMembership

    slug = (request.GET.get("org") or "").strip()
    if not slug:
        referer = request.META.get("HTTP_REFERER") or ""
        path = referer
        for marker in ("://",):
            if marker in path:
                path = "/" + path.split(marker, 1)[1].split("/", 1)[-1]
        m = _STUDIO_PATH_RE.match(path)
        if m:
            slug = m.group(1)
    if slug:
        org = Organization.objects.filter(slug=slug, is_active=True).first()
        if org is None or not request_org_access(request, org).is_member:
            return None
        return org

    memberships = OrgMembership.objects.filter(user=request.user, org__is_active=True)
    key = getattr(request, "api_key", None)
    if key is not None:
        memberships = memberships.filter(org_id=key.org_id)
    memberships = list(memberships.select_related("org")[:2])
    if len(memberships) == 1:
        return memberships[0].org
    return None


def _availability_reason(reason, *, can_configure):
    """Readiness copy must never echo stored provider diagnostics."""
    reason = reason if isinstance(reason, str) else ""
    setup = "The AI assistant is not configured for this organization."
    disabled = "The AI assistant is disabled for this organization."
    report = "Open a report you can view to use the AI assistant."
    if reason == report:
        return report
    if reason == setup:
        return setup if can_configure else "The AI assistant is not configured. An organization admin must set up AI."
    if reason == disabled:
        return disabled if can_configure else "The AI assistant is disabled for this organization. Contact an organization admin."
    credentials = any(word in reason.lower() for word in ("credential", "api key", "authentication"))
    if not can_configure:
        return (
            "AI credentials are missing or invalid. Contact an organization admin."
            if credentials else "AI model or connection setup needs attention. Contact an organization admin."
        )
    if reason in {
        "The AI assistant needs an organization context.",
        "Enter a model or deployment in AI settings.",
        "Unsupported LLM provider.",
        "Workload identity is not authorized for this organization.",
        "Add cloud credentials in AI settings.",
        "No LLM API key configured for this organization. An org admin can add one under AI settings.",
    }:
        return reason
    if credentials:
        return "AI credentials are missing or invalid. Review AI settings."
    if reason.startswith("Set input and output prices"):
        return "Set input and output prices in AI settings to enforce budgets, or leave both budgets blank."
    if reason.startswith("Test the connection"):
        return "Test the connection in AI settings to verify model/API support."
    return "AI model/API compatibility needs verification in AI settings."


def available(request):
    """Instance-level probe kept for backward compatibility.

    Report pages built before the studio-scoped route existed still call this.
    It resolves the org from the query string, the referring studio path or a
    single-org membership, and answers ``available: false`` when it cannot.
    """
    if not request.user.is_authenticated:
        return JsonResponse(
            {"available": False, "reason": "Log in to the portal to use the AI assistant."}
        )
    org = _org_from_request(request)
    if org is None:
        return JsonResponse(
            {"available": False, "reason": "No organization context for the AI assistant."}
        )
    ok, reason = llm.is_available_cached(org)
    reason = "" if ok else _availability_reason(reason, can_configure=request_org_access(request, org).is_org_admin)
    return JsonResponse({"available": ok, "reason": reason})


def _suggestions(toolbox, path: str) -> list[str]:
    """Up to three opening questions for where the viewer is. No model call.

    On a report page: summarise it, explain its first chart, ask about its
    first dataset -- all read from the report's own _meta.json. Elsewhere:
    the studio's three largest categories, or one generic prompt.
    """
    m = _REPORT_PATH_RE.search(path)
    if m:
        if toolbox.is_report_bound and m.group(1) != toolbox.report_slug:
            return []
        details = toolbox.read_meta(m.group(1)).get("details") or {}
        out = ["Summarise this report"]
        # An untitled component reports its class name as its title; that is
        # not something a viewer would ask to have explained.
        charts = [
            r.get("chart_title") for r in details.get("filter_matrix") or []
            if r.get("chart_title") and r.get("chart_title") != r.get("chart_kind")
        ]
        if charts:
            out.append(f"Explain {charts[0]}")
        datasets = [d.get("id") for d in details.get("datasets") or [] if d.get("id")]
        if datasets:
            out.append(f"What does {datasets[0]} show over the last 4 weeks?")
        return out[:3]
    counts: dict[str, int] = {}
    for r in toolbox.reports():
        cat = r.get("category") or "Uncategorized"
        if cat != "Uncategorized":
            counts[cat] = counts.get(cat, 0) + 1
    top = sorted(counts, key=lambda c: (-counts[c], c))[:3]
    return [f"What's in {c}?" for c in top] or ["Which reports cover revenue?"]


def _session_only(view):
    """The panel is the human door; a bearer API key never reaches the chat
    endpoints (the agent door is :mod:`apps.assistant.mcp` -- design §4)."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if getattr(request, "api_key", None) is not None:
            return JsonResponse({"error": "session_required"}, status=403)
        # A long-lived Chat tab must not submit its draft under a different
        # account after another tab changes the browser's session cookie.
        actor = request.headers.get("X-Trellum-Chat-Actor")
        if actor is not None and actor != str(request.user.pk):
            return JsonResponse({
                "code": "identity_changed",
                "error": "Your signed-in account changed. Open Chat again to continue.",
            }, status=403)
        return view(request, *args, **kwargs)

    return wrapper


@require_studio_role(roles.VIEWER)
@_session_only
def studio_available(request, org_slug, studio_slug):  # noqa: ARG001
    from django.middleware.csrf import get_token
    from apps.orgs.models import OrgAssistantConfig

    # The widget probes this before anything else, including from a built
    # report page (which renders no form). Minting the token here guarantees
    # the csrftoken cookie exists for the POSTs that follow.
    get_token(request)
    ok, reason = llm.is_available_cached(request.org)
    restricted = not request.org_roles.has_full_studio_visibility(request.studio)
    report = None
    if ok and restricted:
        match = _REPORT_PATH_RE.search(request.GET.get("path") or "")
        report = _report_for(request.studio, match.group(1)) if match else None
        if report is None or not can_view_report(request.user, report, request=request):
            ok = False
            reason = "Open a report you can view to use the AI assistant."
    toolbox = AssistantToolbox(
        request.studio,
        actor=request.user,
        scope="report" if restricted else "full",
        report=report,
    )
    can_configure = request.org_roles.is_org_admin
    reason = "" if ok else _availability_reason(reason, can_configure=can_configure)
    return JsonResponse({
        "available": ok,
        "reason": reason,
        "studio_name": request.studio.name,
        "actor_id": str(request.user.pk),
        "configured": OrgAssistantConfig.objects.filter(org=request.org).exists(),
        "can_configure": can_configure,
        "can_author_workspace": bool(not restricted and roles.at_least(request.studio_role, roles.DEVELOPER)),
        "settings_url": f"/orgs/{request.org.slug}/settings/assistant" if can_configure else None,
        "suggestions": _suggestions(toolbox, request.GET.get("path") or "") if ok else [],
        "deadline_s": settings.ASSISTANT_TURN_DEADLINE_S,
    })


# ── Budget ──────────────────────────────────────────────────────────────────

@require_studio_role(roles.VIEWER)
@_session_only
def budget(request, org_slug, studio_slug):  # noqa: ARG001
    return JsonResponse(budget_mod.usage_state(request.org, request.user))


# ── Sessions ────────────────────────────────────────────────────────────────


#: Invisible safety bound on the history list: the 200 most recently updated
#: conversations. The popover shows everything the endpoint returns.
SESSION_LIST_CAP = 200


def _session_rows(request):
    from .purposes import requested, partition
    purpose = requested(request)
    rows = partition(AssistantSession.objects.filter(
        user=request.user, org=request.org, studio=request.studio
    ), purpose).select_related("report", "alert_run__rule")
    if purpose == 'report_qa':
        from apps.reports.models import Report
        permitted = visible_reports(request.user, Report.objects.filter(
            studio=request.studio, present_in_scan=True, kind=Report.KIND_REPORT), request=request).order_by().values('pk')
        rows = rows.filter(scope='report', report_id__in=permitted)
        report_slug = request.GET.get('report')
        if report_slug is not None:
            rows = rows.filter(report__slug=report_slug)
        return rows
    restricted = not request.org_roles.has_full_studio_visibility(request.studio)
    from apps.reports.models import Report
    permitted = visible_reports(
        request.user,
        Report.objects.filter(studio=request.studio, present_in_scan=True),
        request=request,
    ).order_by().values("pk")
    if not restricted:
        return rows.filter(Q(scope=AssistantSession.SCOPE_FULL) | Q(
            scope=AssistantSession.SCOPE_REPORT,
            report_id__in=permitted,
            report__isnull=False,
            report__studio=request.studio,
            report__present_in_scan=True,
        ))
    return rows.filter(
        scope=AssistantSession.SCOPE_REPORT,
        report_id__in=permitted,
        report__isnull=False,
        report__studio=request.studio,
        report__present_in_scan=True,
    )


def _get_session(request, session_id: int, *, metadata_only=False) -> AssistantSession:
    """One of the requesting user's sessions in this studio, or 404."""
    rows = _session_rows(request)
    return get_object_or_404(rows.defer("state") if metadata_only else rows, pk=session_id)


def _report_for(studio, slug: str):
    if not slug:
        return None
    from apps.reports.models import Report

    return Report.objects.filter(studio=studio, slug=slug, present_in_scan=True).first()


def caller_role(request) -> str:
    """What the catalogue compares against: ``org_admin`` for an organization
    admin, else the effective studio role the decorator resolved."""
    return actions.ORG_ADMIN if request.org_roles.is_org_admin else request.studio_role


@require_studio_role(roles.VIEWER)
@require_http_methods(["GET", "POST"])
@_session_only
def sessions(request, org_slug, studio_slug):  # noqa: ARG001
    if request.method == "GET":
        from .purposes import requested
        if requested(request) == 'report_qa' and not request.GET.get('report'):
            return JsonResponse({'sessions': []})
        rows = _session_rows(request).order_by("-updated_at", "-pk")[:SESSION_LIST_CAP]
        return JsonResponse({"sessions": [s.to_summary() for s in rows]})

    body = json_body(request)
    from .purposes import requested, LEGACY, REPORT_QA
    purpose = requested(request)
    if not isinstance(body.get('report', ''), str):
        return JsonResponse({'error': 'Report must be a published report slug.'}, status=400)
    report_slug = (body.get("report") or "").strip()
    report = _report_for(request.studio, report_slug)
    full = request.org_roles.has_full_studio_visibility(request.studio)
    if purpose in ('workspace', 'portal'):
        if not full:
            raise Http404
        if report_slug:
            return JsonResponse({'error': 'Use a report reference to start workspace context.'}, status=400)
    if purpose == REPORT_QA and report is not None and report.kind != 'report':
        raise Http404
    if purpose == REPORT_QA or not full:
        if not report_slug:
            return JsonResponse({"error": "A report is required for this conversation."}, status=400)
        from apps.reports.models import Report

        if report is None or not raw_scope_reports(
            request.user, Report.objects.filter(pk=report.pk), request=request
        ).exists():
            raise Http404
        if report_content_block_reason(request.user, report, request=request):
            return JsonResponse(
                {"error": "Report access is unavailable. Contact your administrator."}, status=503
            )
    from .admission import admit, request_key, ChatLimitReached
    try:
        session, created = admit(request, key=request_key(request), report=report,
            scope=AssistantSession.SCOPE_REPORT if purpose == REPORT_QA or not full else AssistantSession.SCOPE_FULL,
            purpose=None if purpose == LEGACY else purpose, title="New conversation")
    except ValueError as exc:
        if isinstance(exc, (ChatLimitReached, StorageError)):
            return exc.response()
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse(session.to_full(), status=201 if created else 200)


@require_studio_role(roles.VIEWER)
@require_http_methods(["GET", "POST"])
@_session_only
def from_alert(request, org_slug, studio_slug, run_id):
    """Review an alert entry; POST intentionally opens one private chat per run."""
    from django.shortcuts import redirect, render
    from apps.alerts.models import AlertRun
    from .admission import admit, ChatLimitReached

    run = get_object_or_404(AlertRun.objects.select_related("rule__report"),
        pk=run_id, rule__studio=request.studio)
    if not can_view_report(request.user, run.rule.report, request=request):
        raise Http404
    if request.method == 'GET':
        return render(request, 'assistant/alert_entry.html', {'run': run})
    try:
        session, _ = admit(request, key=f'alert:{run.pk}', report=run.rule.report,
            alert_run=run, scope='report', purpose='report_qa',
            title=f"Alert: {run.title or run.rule.name}"[:200])
    except ChatLimitReached as exc:
        return render(request, 'assistant/alert_entry.html', {'run': run, 'limit': exc.payload}, status=409)
    except StorageError as exc:
        return render(request, 'assistant/alert_entry.html', {'run': run, 'limit': {
            'error': str(exc), 'manage_url': f'/orgs/{org_slug}/my-chats'}}, status=409)
    return redirect(f"/s/{org_slug}/{studio_slug}/r/{run.rule.report.slug}/?assistant={session.pk}")


@require_studio_role(roles.VIEWER)
@require_http_methods(["GET", "DELETE"])
@_session_only
def session_detail(request, org_slug, studio_slug, session_id):  # noqa: ARG001
    session = _get_session(request, session_id)
    if request.method == "DELETE":
        from apps.core.audit import audit

        from copy import copy
        from django.db import DatabaseError, transaction
        from .work import KeptWorkError, lock_scope

        # Record success only after the kept-work guard permits deletion. Keep
        # audit metadata to identifiers/counts, without conversation text.
        target = copy(session)
        message_count = session.to_summary()["message_count"]
        try:
            with transaction.atomic():
                lock_scope()
                session.delete()
                if audit(request, "assistant.session.delete", target=target, message_count=message_count) is None:
                    raise DatabaseError("Conversation deletion audit could not be recorded.")
        except KeptWorkError as exc:
            return JsonResponse({"error": str(exc), "code": "kept_work"}, status=409)
        except DatabaseError:
            return JsonResponse({"error": "The conversation could not be deleted. It is still saved."}, status=503)
        return JsonResponse({"ok": True})
    from apps.assistant.source_tools import check_history
    from apps.assistant.source_views import hydrate_source_access_cards
    try:
        check_history(session, actor=request.user, studio=request.studio)
    except PermissionDenied:
        return JsonResponse({"error": "Source access changed. Start a new conversation with your current permissions."}, status=403)
    full = session.to_full()
    hydrate_source_access_cards(request.studio, request.user, full["transcript"])
    response = JsonResponse(full)
    response["Cache-Control"] = "no-store"
    return response


# ── The turn: SSE ───────────────────────────────────────────────────────────

def _frame(event: dict) -> bytes:
    payload = json.dumps(event, default=str)
    return (f"event: {event.get('type', 'message')}\n" f"data: {payload}\n\n").encode("utf-8")


def _page_context(page) -> str | None:
    if not isinstance(page, dict):
        return None
    path = str(page.get("path") or "")[:200]
    title = str(page.get("title") or "")[:200]
    if not (path or title):
        return None
    ctx = f"{title} ({path})" if title else path
    chart = page.get("chart")
    if isinstance(chart, dict) and chart.get("title"):
        ctx += (
            f". The viewer is asking about chart '{str(chart.get('title'))[:200]}' "
            f"({str(chart.get('kind') or 'chart')[:50]}, dataset "
            f"{str(chart.get('dataset_id') or 'unknown')[:100]})."
        )
    return ctx


def _format_reply_chart_value(value, value_format="number", currency=None):
    """Format a verified plotted chart value cleanly for quoted reply excerpts."""
    if value is None or isinstance(value, bool):
        return "missing"
    if isinstance(value, (int, float)):
        if value_format == "percent":
            pct = value * 100
            return f"{int(pct)}%" if float(pct).is_integer() else f"{pct:.1f}%"
        num = f"{int(value):,}" if isinstance(value, int) or float(value).is_integer() else f"{value:,.2f}"
        if value_format == "currency":
            return f"{currency} {num}" if currency else num
        return num
    return str(value)


def _resolve_reply_to(raw, session) -> dict | None:
    """Resolve a client-selected reply target against the session's own visible assistant messages."""
    if not isinstance(raw, dict):
        return None
    idx = raw.get("index")
    if type(idx) is not int or idx < 0:
        return None
    assistant_items = []
    for entry in session.visible_transcript:
        if entry.get("role") != "assistant":
            continue
        content = entry.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
        charts = entry.get("charts") if isinstance(entry.get("charts"), list) else []
        text_indices = [bi for bi, b in enumerate(blocks) if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        last_ti = text_indices[-1] if text_indices else None
        for bi in text_indices:
            assistant_items.append((str(blocks[bi]["text"]), charts if bi == last_ti else []))
    if idx >= len(assistant_items):
        return None
    text_body, charts = assistant_items[idx]
    chart_idx = raw.get("chart_index")
    if chart_idx is not None:
        if type(chart_idx) is not int or not 0 <= chart_idx < len(charts):
            return None
        chart = charts[chart_idx]
        title = str(chart.get("title") or "Chart")
        labels = chart.get("labels") if isinstance(chart.get("labels"), list) else []
        point_idx = raw.get("point_index")
        if point_idx is not None:
            if type(point_idx) is not int or not 0 <= point_idx < len(labels):
                return None
            x_label = str(labels[point_idx])
            vfmt = chart.get("valueFormat") or "number"
            cur = chart.get("currency")
            out = {"index": idx, "chart_index": chart_idx, "point_index": point_idx}
            if chart.get("chartType") == "doughnut":
                data = chart.get("data") if isinstance(chart.get("data"), list) else []
                val = data[point_idx] if point_idx < len(data) else None
                excerpt = f'Chart "{title}" · {x_label}: {_format_reply_chart_value(val, vfmt, cur)}'
            else:
                datasets = chart.get("datasets") if isinstance(chart.get("datasets"), list) else []
                series_idx = raw.get("series_index", 0)
                if type(series_idx) is not int or not 0 <= series_idx < len(datasets):
                    return None
                ds = datasets[series_idx]
                vals = ds.get("data") if isinstance(ds.get("data"), list) else []
                val = vals[point_idx] if point_idx < len(vals) else None
                fmt_val = _format_reply_chart_value(val, vfmt, cur)
                if len(datasets) > 1 and ds.get("label"):
                    excerpt = f'Chart "{title}" · {ds["label"]} · {x_label}: {fmt_val}'
                else:
                    excerpt = f'Chart "{title}" · {x_label}: {fmt_val}'
                out["series_index"] = series_idx
            excerpt = " ".join(excerpt.split()).strip()
            out["excerpt"] = (excerpt[:399] + "…") if len(excerpt) > 400 else excerpt
            return out
        kind_label = str(chart.get("kind") or "chart").replace("_", " ")
        excerpt = " ".join(f'Chart "{title}" ({kind_label})'.split()).strip()
        return {
            "index": idx,
            "chart_index": chart_idx,
            "excerpt": (excerpt[:399] + "…") if len(excerpt) > 400 else excerpt,
        }
    text = " ".join(text_body.split()).strip()
    if not text:
        return None
    excerpt = (text[:1199] + "…") if len(text) > 1200 else text
    return {"index": idx, "excerpt": excerpt}


@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def session_message(request, org_slug, studio_slug, session_id):  # noqa: ARG001
    request_started = time.monotonic()
    from . import storage
    raw_len = request.META.get('CONTENT_LENGTH')
    if raw_len not in (None, ''):
        try:
            content_length = int(raw_len)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid Content-Length header.'}, status=400)
        if content_length < 0:
            return JsonResponse({'error': 'Invalid Content-Length header.'}, status=400)
        if content_length > storage.BODY_BYTES:
            return JsonResponse({'code': 'chat_payload_too_large', 'error': 'This chat request exceeds 64 KiB.'}, status=413)
    if not hasattr(request, '_body'):
        from io import BytesIO
        request._body = request.read(storage.BODY_BYTES + 1)
        request._stream = BytesIO(request._body)
    if len(request.body) > storage.BODY_BYTES:
        return JsonResponse({'code': 'chat_payload_too_large', 'error': 'This chat request exceeds 64 KiB. Your saved history is unchanged.'}, status=413)
    session = _get_session(request, session_id)
    body = json_body(request)
    if body.get("cancel_turn") is True:
        from . import turns
        return JsonResponse({"cancelled": turns.cancel(session)})
    from . import turn_stream

    workspace_turn = session.purpose == "workspace"
    if workspace_turn and not turn_stream.slots.acquire(blocking=False):
        return JsonResponse(
            {"error": "Chat is busy. Your message was not sent. Try again shortly.", "code": "chat_busy"},
            status=503,
        )
    release_slot = workspace_turn
    try:
        result = _message_events(request, session, body, request_started)
        if isinstance(result, HttpResponse):
            return result
        if workspace_turn:
            try:
                result = turn_stream.TurnStream(result)
            except RuntimeError:
                from . import turns
                turns.release(session)
                return JsonResponse({"error": "Chat could not start this reply."}, status=503)
            release_slot = False
        response = StreamingHttpResponse(result, content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response
    finally:
        if release_slot:
            turn_stream.slots.release()


def _message_events(request, session, body, request_started):
    from . import storage
    from . import context_refs
    continuing = bool(body.get('resume_source_query') or body.get('resume_private_run'))
    active_ref = session.state.get('_turn_active_report_ref') if continuing else None
    try:
        supplied_refs = context_refs.validate(body.get('context_refs', []))
        if continuing and (supplied_refs or 'active_report' in body):
            return JsonResponse({'error': 'Continuations cannot replace their context.'}, status=400)
        refs = session.state.get('_turn_context_refs', []) if continuing else supplied_refs
        if not continuing and 'active_report' in body:
            active, = context_refs.validate([body['active_report']])
            if active['kind'] != 'work' or 'revision' not in active:
                raise ValueError('The open report needs a versioned work reference.')
            active_ref = active['id']
            if active not in refs:
                refs = [*refs, active]
        resolved = context_refs.resolve(refs, studio=request.studio, actor=request.user, session=session)
        active_report = next((item for item in resolved if item['id'] == active_ref), None)
        if active_ref and (not active_report or active_report.get('output_kind') != 'report'):
            raise PermissionDenied
        # Missing client revisions mean "pin now", never "follow latest" at
        # later tool/delivery boundaries or a durable continuation.
        refs = [{key: item[key] for key in ('kind', 'id', 'revision')} for item in resolved]
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except PermissionDenied:
        if active_ref and not continuing:
            return JsonResponse({'code': 'active_report_changed',
                'error': 'The open report or an attachment is unavailable or changed. Open the current report version and check your attachments.'},
                status=403)
        return JsonResponse({'error': 'Conversation context is unavailable or changed.'}, status=403)
    if session.purpose != 'workspace' and continuing:
        return JsonResponse({'error': 'Continue admitted private work from its workspace conversation.'}, status=403)
    message = (body.get("message") or "").strip()
    resume_id = body.get("resume_source_query")
    private_resume = body.get('resume_private_run')
    if not message and not resume_id and not private_resume:
        return JsonResponse({'error': "missing 'message'"}, status=400)
    if sum(bool(v) for v in (message, resume_id, private_resume)) != 1:
        return JsonResponse({'error': 'Supply exactly one message or continuation identity.'}, status=400)
    if session.state.get('_private_run_continuing'):
        return JsonResponse({'error': 'The provider continuation has an unconfirmed outcome; it cannot be replayed.',
            'code': 'continuation_unconfirmed'}, status=409)
    if session.state.get('_private_run_pending') and not private_resume:
        return JsonResponse({'error': 'A private run continuation is outstanding.',
            'private_run_pending': session.state['_private_run_pending']}, status=409)
    from apps.assistant.source_tools import check_history, resume
    try:
        check_history(session, actor=request.user, studio=request.studio)
    except PermissionDenied:
        return JsonResponse({"error": "Source access changed. Start a new conversation with your current permissions."}, status=403)
    if session.state.get("_source_pending") and not resume_id:
        return JsonResponse({"error": "A source read is still in progress.", "source_pending": session.state["_source_pending"]}, status=409)

    page = body.get("page") or {}
    reply_to = _resolve_reply_to(body.get("reply_to"), session) if message else None
    if session.scope == AssistantSession.SCOPE_REPORT and isinstance(page, dict):
        match = _REPORT_PATH_RE.search(str(page.get("path") or ""))
        if match and match.group(1) != getattr(session.report, "slug", None):
            return JsonResponse(
                {"error": "Start a new conversation for this report.", "code": "report_context_changed"},
                status=409,
            )
    page_context = _page_context(page)
    if resolved:
        # Labels and IDs are quoted data, never caller-authored evidence/instructions.
        page_context = (page_context or '') + '\nAttached context references (metadata only): ' + json.dumps(resolved)

    ok, reason = llm.is_available(request.org)
    if not ok:
        return JsonResponse({"error": _availability_reason(reason, can_configure=request.org_roles.is_org_admin)}, status=503)

    allowed, reason = budget_mod.precheck(request.org, request.user)
    if not allowed:
        return JsonResponse({"error": reason}, status=402)

    config = llm.LLMConfig.for_org(request.org)
    if config is None:  # raced with an admin disabling assistant
        return JsonResponse({"error": "The AI assistant is disabled for this organization."}, status=503)

    toolbox = AssistantToolbox(
        request.studio,
        share_report_source=config.share_report_source,
        actor=request.user,
        scope=session.scope,
        report=session.report,
        role=caller_role(request), may_write=config.actions_enabled, session=session,
    )

    from . import table_reports
    table_reports.pin_turn(toolbox, continuing=continuing)

    if not session.transcript:
        session.title = infer_title(message)
    org, user = request.org, request.user
    deadline_s = settings.ASSISTANT_TURN_DEADLINE_S
    deadline = time.monotonic() + deadline_s

    def remaining() -> float:
        return deadline - time.monotonic()

    # A provider failure carries a technical ``detail`` line; only someone who
    # can fix the configuration gets to see it.
    is_admin = request.org_roles.is_org_admin
    studio = request.studio

    def check_workspace_access():
        if session.purpose == "workspace" and toolbox._access_error(force=True):
            raise PermissionDenied("Workspace access changed.")

    # One reply at a time per conversation. A conditional UPDATE is the
    # whole lock: it succeeds only when no other turn holds the row, and the
    # claim expires with the deadline so a dead worker cannot wedge it.
    from . import turns
    from .authoring_access import remember
    try:
        claimed = turns.claim(session, deadline_s + 10)
    except storage.StorageError as exc:
        return JsonResponse({'code': exc.code, 'error': str(exc)}, status=409)
    if not claimed:
        if session.proposals.filter(status=ProposedAction.APPROVED).exists():
            return JsonResponse(
                {"error": "An approved action on this conversation has an unconfirmed outcome. Start a new conversation.",
                 "code": "action_unconfirmed"},
                status=409,
            )
        return JsonResponse(
            {"error": "A reply is still streaming in another tab.", "code": "busy"}, status=409
        )
    if not continuing:
        session.state['_turn_context_refs'] = refs
        if active_ref:
            session.state['_turn_active_report_ref'] = active_ref
        else:
            session.state.pop('_turn_active_report_ref', None)
    toolbox.context_refs = refs
    if len(resolved) == 1 and resolved[0]["kind"] == "source":
        toolbox.attached_source_id = resolved[0]["source_id"]
    toolbox.checkpoint = lambda: turns.checkpoint(session)
    try:
        # Attachments become durable authorization dependencies before disclosure.
        context_refs.remember(toolbox, refs)
        remember(toolbox)
        check_history(session, actor=user, studio=request.studio)
    except storage.StorageError as exc:
        turns.release(session)
        return exc.response()
    except PermissionDenied:
        turns.release(session)
        return JsonResponse({"error": "Source access changed. Start a new conversation."}, status=403)
    if session.state.get('_private_run_continuing'):
        turns.release(session)
        return JsonResponse({'error': 'The provider continuation cannot be replayed.',
            'code': 'continuation_unconfirmed'}, status=409)
    if session.state.get('_private_run_pending') and not private_resume:
        turns.release(session)
        return JsonResponse({'error': 'A private run continuation is outstanding.'}, status=409)
    if private_resume:
        from .private_runs import resume as resume_private
        try:
            if not resume_private(session, actor=user, studio=request.studio,
                    run_uuid=private_resume, provider_identity=llm._connection_identity(config)):
                turns.release(session)
                return JsonResponse({'error': 'The private run is still running.'}, status=409)
            message = None
            toolbox.private_resume = True
        except Exception as exc:
            turns.release(session)
            return JsonResponse({'error': 'This private run cannot resume this conversation.'},
                status=403 if isinstance(exc, PermissionDenied) else 400)
    if not resume_id and not private_resume:
        if session.state.get("_source_pending"):
            turns.release(session)
            return JsonResponse({"error": "A source read is still in progress.", "source_pending": session.state["_source_pending"]}, status=409)
        session.state["_source_steps"] = 0
        session.state["_question_clock"] = timezone.now().isoformat()
        if not session.transcript:
            session.title = infer_title(message)
    resumed_evidence = None
    if resume_id:
        try:
            if not resume(session, actor=user, studio=request.studio, query_id=resume_id):
                turns.release(session)
                return JsonResponse({"error": "The source read is still running."}, status=409)
            message = None
            resumed_evidence = next((e.get("provenance") for e in reversed(session.transcript)
                                     if e.get("role") == "tool" and (e.get("provenance") or {}).get("query_id") == str(resume_id)), None)
        except Exception as exc:
            turns.release(session)
            # Never expose UUID parsing, SQL, or driver exceptions.
            return JsonResponse({"error": "This source read cannot resume this conversation."}, status=403 if isinstance(exc, PermissionDenied) else 400)

    from apps.assistant.insights import TurnRecorder

    trigger = "private_resume" if private_resume else ("source_resume" if resume_id else "message")
    recorder = TurnRecorder(
        org=org,
        studio=request.studio,
        user=user,
        session=session,
        purpose=session.purpose or "legacy",
        trigger=trigger,
        provider=config.provider,
        model=config.model,
        request_id=getattr(request, "request_id", "") or "",
    )

    def events():
        # turn_start goes out BEFORE the prompt is assembled. Building it walks
        # every built report in the studio to refresh the data catalog, and
        # doing that above this generator meant the browser waited on it with
        # an idle connection and no way to show that anything was happening.
        yield _frame({"type": "turn_start", "session_id": session.pk, "model": config.model})
        try:
            turns.check(session)
            check_workspace_access()
            if private_resume:
                check_history(session, actor=user, studio=studio)
                result = getattr(session, '_private_result_delivery', None)
                if result:
                    yield _frame({'type': 'private_result', **result})
            if resumed_evidence:
                check_history(session, actor=user, studio=studio)
                yield _frame({"type": "source_evidence", "evidence": resumed_evidence})
            answer_text = []
            answer_bytes = 0
            from datetime import datetime
            question_clock = session.state.get("_question_clock")
            from .source_tools import workspace_route
            workspace_route(toolbox, message, resolved, active_report=active_report)
            system_blocks = build_system_prompt(toolbox, now=datetime.fromisoformat(question_clock) if question_clock else None)
            turns.check(session)
            next_turn_check = time.monotonic() + 1.0
            for event in llm.stream_turn(
                config,
                session.state,
                message,
                toolbox=toolbox,
                system_blocks=system_blocks,
                page_context=page_context,
                reply_to=reply_to,
                max_tokens=settings.ASSISTANT_MAX_OUTPUT_TOKENS,
                remaining=remaining,
                deadline_s=deadline_s,
                recorder=recorder,
            ):
                # Draft text is buffered, and keepalives disclose no content.
                # Bound progress checks by time, while checking every delivery
                # or tool boundary immediately. Tools and saves also fence
                # independently against the persisted generation.
                now = time.monotonic()
                if event.get("type") not in ("text_delta", "keepalive") or now >= next_turn_check:
                    turns.check(session)
                    context_refs.resolve(refs, studio=studio, actor=user, session=session)
                    next_turn_check = now + 1.0
                # Publish a complete server-rendered answer only at done.
                # Usage, source pauses and errors cannot flush partial text.
                if event.get("type") == "text_delta":
                    answer_bytes += len(event.get("text", "").encode())
                    if answer_bytes > 65536:
                        raise ValueError("Answer exceeds the delivery bound.")
                    answer_text.append(event)
                    continue
                if event.get("type") in ("usage", "done", "tool_use", "tool_result", "source_wait", "private_run_wait"):
                    check_workspace_access()
                    check_history(session, actor=user, studio=studio)
                if event.get("type") == "done":
                    if answer_text:
                        recorder.first_table_ready(session.state.get("_answer_review") or {}, request_started)
                    for buffered in answer_text:
                        yield _frame(buffered)
                    answer_text.clear()
                    answer_bytes = 0
                elif event.get("type") in ("error", "source_wait", "private_run_wait", "tool_use", "tool_result"):
                    answer_text.clear()
                    answer_bytes = 0
                if event.get("type") == "keepalive":
                    # An SSE comment, not an event: keeps the connection warm
                    # through a long tool call without the client parsing it.
                    yield b": keepalive\n\n"
                    continue
                if event.get("type") == "usage":
                    if event.get("cost_delta_usd") is not None:
                        budget_mod.record(org, user, event["cost_delta_usd"])
                recorder.observe(event)
                if event.get("type") == "error" and not is_admin:
                    event.pop("detail", None)
                yield _frame(event)
                # Enforce the cap between tool-use iterations too: a single
                # user message can drive many API calls.
                if event.get("type") == "usage":
                    still_ok, why = budget_mod.precheck(org, user)
                    if not still_ok:
                        recorder.record_error("budget", why)
                        yield _frame({"type": "error", "code": "budget", "message": why})
                        break
        except storage.StorageError as exc:
            recorder.record_error(exc.code, str(exc))
            yield _frame({'type': 'error', 'code': exc.code, 'message': str(exc)})
        except turns.StaleTurnError:
            msg = "This reply was stopped or superseded in another tab."
            recorder.record_error("turn_cancelled", msg)
            yield _frame({"type": "error", "code": "turn_cancelled", "message": msg})
        except PermissionDenied:
            msg = "Source access changed. Start a new conversation with your current permissions."
            recorder.record_error("access_changed", msg)
            yield _frame({"type": "error", "code": "access_changed", "message": msg})
        except Exception:  # provider exceptions can contain credentials or prompts
            logger.warning("assistant: turn failed (session %s)", session.pk)
            msg = "The assistant hit an unexpected error. Try again."
            recorder.record_error("unavailable", msg)
            yield _frame({"type": "error", "code": "unavailable", "message": msg})
        finally:
            try:
                turns.checkpoint(session, release=True)
            except Exception:
                turns.release(session)
            recorder.finish(session_state=session.state)
        yield _frame({
            "type": "turn_end",
            "session_id": session.pk,
            "updated_at": session.updated_at.timestamp() if session.updated_at else None,
        })

    return events()


# ── Proposed actions: the user's decision ───────────────────────────────────

def _open_proposal(request, proposal_id: int):
    """The caller's own, still-open proposal, or the JSON refusal to send.

    Private like sessions (another user's id is a 404). Decided is 409,
    expired is 410 -- and a stale card is marked expired on the way out. A
    streaming turn holds the transcript, so a decision waits for it (409
    ``busy``, the same answer a second message gets).
    """
    proposal = get_object_or_404(
        ProposedAction.objects.select_related("session", "session__report"),
        pk=proposal_id,
        user=request.user,
        org=request.org,
        studio=request.studio,
        session__in=_session_rows(request),
    )
    now = timezone.now()
    if proposal.status != ProposedAction.PROPOSED:
        return None, JsonResponse(
            {"error": f"This action was already {proposal.status}.", "status": proposal.status,
             "result": proposal.result, "code": "action_unconfirmed" if proposal.status == "approved" else "action_decided"},
            status=409,
        )
    if proposal.expires_at < now:
        expired = ProposedAction.objects.filter(pk=proposal.pk,
            status=ProposedAction.PROPOSED, expires_at__lt=now).update(status=ProposedAction.EXPIRED)
        if not expired:
            proposal.refresh_from_db(fields=['status'])
            return None, JsonResponse(
                {'error': 'This action was already decided.', 'status': proposal.status}, status=409)
        return None, JsonResponse(
            {"error": "This proposal has expired. Ask again.", "status": ProposedAction.EXPIRED}, status=410
        )
    until = proposal.session.in_flight_until
    if until and until > now:
        return None, JsonResponse(
            {"error": "A reply is still streaming in another tab.", "code": "busy"}, status=409
        )
    return proposal, None


@transaction.atomic
def _close_proposal(proposal: ProposedAction, status: str, result: str) -> JsonResponse:
    """Record the decision on the row, on the card's transcript copy and as a
    tool entry, then answer with the line the panel sends back as the next
    user turn."""
    from .work import lock_scope
    lock_scope()
    session = AssistantSession.objects.select_for_update().filter(pk=proposal.session_id).first()
    if session is None or session.turn_token or session.in_flight_until:
        return JsonResponse({'error': 'This conversation is busy or unavailable.'}, status=409)
    # An admitted approval owns its acknowledgement until closed; a concurrent
    # reject must not replace that ownership while external work is running.
    fresh = ProposedAction.objects.get(pk=proposal.pk)
    if status == ProposedAction.REJECTED and fresh.status != ProposedAction.PROPOSED:
        return JsonResponse({'error': 'This action was already decided.'}, status=409)
    proposal.status, proposal.result, proposal.decided_at = status, result, timezone.now()
    proposal.save(update_fields=["status", "result", "decided_at"])
    verb = "rejected" if status == ProposedAction.REJECTED else "approved"
    line = f"Action #{proposal.pk} {verb}" + (f": {result}" if result else ".")
    for entry in session.transcript:
        if (entry.get("proposal") or {}).get("id") == proposal.pk:
            entry["proposal"].update(status=status, result=result)
    session.transcript.append({
        "role": "tool",  # no tool_use_id: the panel's record, not replayed to the model
        "name": proposal.tool,
        "proposal_id": proposal.pk,
        "input": proposal.arguments,
        "result": line,
        "is_error": status == ProposedAction.FAILED,
        "ts": time.time(),
    })
    session._storage_recovery = True
    session.save(update_fields=["state", "updated_at", "turn_token", "in_flight_until"])
    from . import storage
    storage.release(session)
    return JsonResponse({"id": proposal.pk, "status": status, "result": result, "message": line})


@transaction.atomic
def _claim_proposal(proposal):
    """Persist admission before external action; uncertain approval stays fenced."""
    from .work import lock_scope
    lock_scope()
    session = AssistantSession.objects.select_for_update().filter(pk=proposal.session_id).first()
    if (session is None or session.turn_token or session.in_flight_until
            or session.proposals.filter(status=ProposedAction.APPROVED).exists()):
        return False
    changed = ProposedAction.objects.filter(pk=proposal.pk, status=ProposedAction.PROPOSED,
        expires_at__gt=timezone.now()).update(status=ProposedAction.APPROVED)
    if not changed:
        return False
    from . import storage
    storage.reserve(session, key='proposal:' + str(proposal.pk),
        binding=[proposal.tool, proposal.arguments], recovery=storage.FRAME_BYTES + 524288,
        call_id='proposal:' + str(proposal.pk))
    AssistantSession.objects.filter(pk=session.pk).update(updated_at=timezone.now())
    return True


@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def proposal_approve(request, org_slug, studio_slug, proposal_id):  # noqa: ARG001
    """Run the action under the approver's CURRENT role and org policy --
    both may have changed since the model proposed it. The body carries the
    values for ``secret_fields``; they reach the action and nothing else."""
    proposal, refusal = _open_proposal(request, proposal_id)
    if refusal is not None:
        return refusal
    if proposal.session.purpose != 'portal':
        return JsonResponse({'error': 'Management actions require a Portal conversation.'}, status=403)
    if proposal.session.scope == AssistantSession.SCOPE_REPORT and (
        proposal.tool != "run_report"
        or proposal.arguments.get("slug") != proposal.session.report.slug
    ):
        return JsonResponse({"error": "You can no longer approve this action."}, status=403)
    from . import storage
    config = llm.LLMConfig.for_org(request.org)
    if (
        config is None or not config.actions_enabled
        or actions.rank(caller_role(request)) < actions.rank(proposal.required_role)
    ):
        return JsonResponse({"error": "You can no longer approve this action."}, status=403)
    if proposal.tool not in {'run_report', 'publish_repo_changes', 'create_alert', 'update_alert', 'configure_data_source', 'test_data_source'}:
        return JsonResponse({'code': 'chat_action_receipt_unavailable',
            'error': 'This action cannot guarantee a bounded durable acknowledgement. Use its management page.'}, status=409)
    try:
        claimed = _claim_proposal(proposal)
    except storage.StorageError as exc:
        return JsonResponse({'code': exc.code, 'error': str(exc)}, status=409)
    if not claimed:
        return JsonResponse({'error': 'This action is busy or was already decided.'}, status=409)
    body = json_body(request)
    secrets = {k: body[k] for k in proposal.secret_fields if body.get(k)}
    if proposal.tool in ('configure_data_source', 'test_data_source'):
        # IO happens after committed admission and outside every DB lock. The
        # credential adapter commits a bounded factual save receipt atomically.
        try:
            result = actions.execute(request, proposal.tool, proposal.arguments, secrets,
                proposal_id=proposal.pk, receipt_protocol=True)
            status = ProposedAction.EXECUTED
        except actions.ActionFailed as exc:
            result, status = str(exc), ProposedAction.FAILED
        except Exception:
            logger.exception('assistant: proposal %s failed', proposal.pk)
            status = ProposedAction.FAILED
            if proposal.tool == 'test_data_source':
                result = 'Connection test failed unexpectedly. See the data source management page.'
            else:
                proposal.refresh_from_db(fields=['result'])
                result = (
                    'Credentials saved; connection test could not be confirmed. See the data source management page.'
                    if proposal.result else
                    'The credentials could not be saved; no data source change was committed.'
                )
        try:
            audit(request, 'assistant.proposal.approve', target=proposal,
                tool=proposal.tool, proposal_id=proposal.pk, status=status)
            return _close_proposal(proposal, status, result)
        except DatabaseError:
            return JsonResponse({'code': 'action_unconfirmed', 'status': ProposedAction.APPROVED, 'error':
                'The action outcome is unconfirmed. Saved operation facts are retained; it will not be replayed.'}, status=409)
    # These adapters only enqueue database intent or mutate database rows. Their
    # effect and full acknowledgement share this transaction; no provider/network
    # call occurs under the locks. Unexpected outcomes roll the mutation back.
    try:
        with transaction.atomic():
            from .work import lock_scope
            lock_scope()
            result = actions.execute(request, proposal.tool, proposal.arguments, secrets, proposal_id=proposal.pk)
            storage.serialized(result, maximum=16384)
            response = _close_proposal(proposal, ProposedAction.EXECUTED, result)
            if response.status_code >= 400:
                raise storage.StorageError()
            audit(request, 'assistant.proposal.approve', target=proposal,
                tool=proposal.tool, proposal_id=proposal.pk, status=ProposedAction.EXECUTED)
            return response
    except DatabaseError:
        logger.exception('assistant: proposal %s database error rolled back', proposal.pk)
        try:
            return _close_proposal(proposal, ProposedAction.FAILED,
                'The action transaction could not be completed; no management change was committed.')
        except DatabaseError:
            return JsonResponse({'code': 'action_unconfirmed', 'status': ProposedAction.APPROVED,
                'error': 'The action outcome is unconfirmed. It will not be replayed.'}, status=409)
    except actions.ActionFailed as exc:
        result = str(exc)
        try:
            storage.serialized(result, maximum=16384)
        except storage.StorageError:
            result = 'The action was refused. See its management page.'
        return _close_proposal(proposal, ProposedAction.FAILED, result)
    except Exception:
        logger.exception('assistant: proposal %s rolled back', proposal.pk)
        return _close_proposal(proposal, ProposedAction.FAILED,
            'The action transaction was rolled back; no management change was committed.')



@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def proposal_reject(request, org_slug, studio_slug, proposal_id):  # noqa: ARG001
    proposal, refusal = _open_proposal(request, proposal_id)
    if refusal is not None:
        return refusal
    reason = str(json_body(request).get("reason") or "").strip()[:500]
    audit(
        request, "assistant.proposal.reject", target=proposal,
        tool=proposal.tool, proposal_id=proposal.pk, reason=reason,
    )
    return _close_proposal(proposal, ProposedAction.REJECTED, reason)
