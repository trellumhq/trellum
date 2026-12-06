"""Session-owned source query status, cancellation, and restricted source access requests."""
from io import BytesIO

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from apps.assistant import source_queries, storage
from apps.assistant.models import AssistantSession, OrgSourcePolicy, SourceAccessRequest, SourceQuery, SourceReadGrant
from apps.assistant.source_access import (
    _grants_base_qs,
    actor_has_source_grant,
    org_covered_source_ids,
    source_configure_url,
    supported_sources_queryset,
)
from apps.assistant.source_models import is_source_eligible
from apps.assistant.source_tools import evidence
from apps.assistant.views import _get_session, _session_only
from apps.core import roles
from apps.core.audit import audit
from apps.core.http import json_body
from apps.core.permissions import require_studio_role
from apps.core.request_access import actor_studio_access
from apps.datasources.catalog import effective_bindings
from apps.datasources.models import RepoDataSource, SSH_FIELDS
from apps.orgs.models import OrgAssistantConfig


_MAX_PENDING_REQUESTS_PER_USER_STUDIO = 20


def _approver_role_for(ds, studio, actor) -> str:
    if ds.studio_id is not None:
        return "studio_admin"
    covered = OrgSourcePolicy.objects.filter(
        org_id=studio.org_id, datasource_id=ds.pk, enabled=True
    ).filter(Q(users=actor) | Q(groups__memberships__user=actor)).exists()
    return "studio_admin" if covered else "organization_admin"


def _serialize_access_request(req: SourceAccessRequest, studio, *, approver_role: str) -> dict:
    cancel_url = (
        reverse("studio-assistant-source-access-request-cancel", kwargs={
            "org_slug": studio.org.slug, "studio_slug": studio.slug, "request_id": req.pk,
        })
        if req.status == SourceAccessRequest.PENDING else ""
    )
    return {
        "id": str(req.pk),
        "datasource_name": req.datasource.name,
        "datasource_type": req.datasource.type,
        "scope": req.datasource.scope,
        "status": req.status,
        "reason": req.reason,
        "decision_note": req.decision_note,
        "approver_role": approver_role,
        "cancel_url": cancel_url,
        "created_at": req.created_at.isoformat() if req.created_at else None,
        "decided_at": req.decided_at.isoformat() if req.decided_at else None,
    }


def hydrate_source_access_cards(studio, actor, transcript: list) -> None:
    """Refresh live request/grant status onto serialized transcript access cards in batch."""
    cards = [
        entry["source_access_card"]
        for entry in transcript
        if isinstance(entry, dict) and entry.get("role") == "tool" and isinstance(entry.get("source_access_card"), dict)
    ]
    if not cards:
        return
    names = list({c.get("datasource_name") for c in cards if c.get("datasource_name")})
    if not names:
        return
    latest_by_name: dict[str, SourceAccessRequest] = {}
    for req in (
        SourceAccessRequest.objects.filter(studio=studio, requester=actor, datasource__name__in=names)
        .select_related("datasource")
        .order_by("-created_at")[:100]
    ):
        latest_by_name.setdefault(req.datasource.name, req)
    access = actor_studio_access(actor, studio)
    sources = effective_bindings(studio).filter(name__in=names).select_related("org", "studio__org")
    if access.role and access.full and OrgAssistantConfig.objects.filter(org_id=studio.org_id, enabled=True).exists():
        grants = _grants_base_qs(studio, actor).filter(datasource_id=OuterRef("pk"))
        sources = sources.annotate(has_grant=Exists(grants))
    declarations = {
        row.name: row for row in RepoDataSource.objects.filter(studio=studio, present=True, name__in=names)
    }
    sources_by_name = {
        ds.name: ds for ds in sources if is_source_eligible(ds, studio=studio, declaration=declarations.get(ds.name))
    }
    covered_ids = org_covered_source_ids(studio, actor, [ds.pk for ds in sources_by_name.values() if ds.studio_id is None])
    for card in cards:
        name = card.get("datasource_name")
        ds = sources_by_name.get(name)
        card["configure_url"] = ""
        if ds and card.get("scope", ds.scope) != ds.scope:
            ds = None
        if ds and getattr(ds, "has_grant", False):
            card["already_authorized"] = True
            card["request_status"] = "approved"
            card["pending_request_id"] = None
            card["cancel_url"] = ""
            continue
        if ds and ds.is_ai_discoverable:
            approver_role = "studio_admin" if ds.studio_id is not None or ds.pk in covered_ids else "organization_admin"
            card["approver_role"] = approver_role
            card["configure_url"] = source_configure_url(studio, ds, access, approver_role)
        req = latest_by_name.get(name)
        card["already_authorized"] = False
        if req is None or req.status == SourceAccessRequest.APPROVED:
            card["request_status"] = "none"
            card["decision_note"] = ""
            card["pending_request_id"] = None
            card["cancel_url"] = ""
            continue
        card["request_status"] = req.status
        card["decision_note"] = req.decision_note
        if req.status == SourceAccessRequest.PENDING:
            card["pending_request_id"] = str(req.pk)
            card["cancel_url"] = reverse("studio-assistant-source-access-request-cancel", kwargs={
                "org_slug": studio.org.slug, "studio_slug": studio.slug, "request_id": req.pk,
            })
        else:
            card["pending_request_id"] = None
            card["cancel_url"] = ""


@require_studio_role(roles.VIEWER)
@require_http_methods(["GET", "POST"])
@_session_only
def query_status(request, org_slug, studio_slug, session_id, query_id):
    session = _get_session(request, session_id)
    try:
        context = dict(actor=request.user, studio=request.studio, session=session)
        if request.method == "POST":
            payload = source_queries.request_cancel(query_id, **context)
        else:
            payload = source_queries.public_result(query_id, observe=True, **context)
        if payload.get("result"):
            job = SourceQuery.objects.get(pk=query_id, session=session, user=request.user)
            payload["evidence"] = evidence(job, payload)
        payload["status_url"] = request.path
        response = JsonResponse(payload, status=202 if payload["state"] in SourceQuery.ACTIVE_STATES else 200)
    except PermissionDenied:
        response = JsonResponse({"error": "This source read is no longer accessible."}, status=403)
    response["Cache-Control"] = "no-store"
    return response


@require_studio_role(roles.VIEWER)
@require_http_methods(["GET", "POST"])
@_session_only
def source_access_requests(request, org_slug, studio_slug):
    studio = request.studio
    if not request.org_roles.has_full_studio_visibility(studio) or not OrgAssistantConfig.objects.filter(org=request.org, enabled=True).exists():
        return JsonResponse({"error": "Source access requests are unavailable here."}, status=403)

    if request.method == "GET":
        rows = list(
            SourceAccessRequest.objects.filter(studio=studio, requester=request.user)
            .select_related("datasource")
            .order_by("-created_at")[:50]
        )
        org_ids = [r.datasource_id for r in rows if r.datasource.studio_id is None]
        covered = set(
            OrgSourcePolicy.objects.filter(org_id=request.org.pk, datasource_id__in=org_ids, enabled=True)
            .filter(Q(users=request.user) | Q(groups__memberships__user=request.user))
            .values_list("datasource_id", flat=True)
        ) if org_ids else set()
        items = [
            _serialize_access_request(
                r, studio,
                approver_role="studio_admin" if (r.datasource.studio_id is not None or r.datasource_id in covered) else "organization_admin",
            )
            for r in rows
        ]
        response = JsonResponse({"requests": items})
        response["Cache-Control"] = "no-store"
        return response

    if not hasattr(request, "_body"):
        request._body = request.read(storage.BODY_BYTES + 1)
        request._stream = BytesIO(request._body)
    if len(request.body) > storage.BODY_BYTES:
        return JsonResponse({"error": "Request body too large."}, status=413)
    body = json_body(request)
    datasource_name = str(body.get("datasource_name") or "").strip()
    reason = " ".join(str(body.get("reason") or "").split())[:500]
    session_id = body.get("session_id")

    if not datasource_name:
        return JsonResponse({"error": "Data source not found."}, status=404)

    ds = supported_sources_queryset(studio).exclude(ai_discoverable=False).filter(name=datasource_name).first()
    if ds is not None and not is_source_eligible(ds, studio=studio):
        ds = None
    if ds is None:
        return JsonResponse({"error": "Data source not found."}, status=404)

    if actor_has_source_grant(studio, request.user, ds):
        return JsonResponse({"error": "You already have AI access to this data source."}, status=409)

    session = None
    if session_id not in (None, ""):
        if type(session_id) is not int and not (isinstance(session_id, str) and session_id.isdigit()):
            return JsonResponse({"error": "Invalid assistant session."}, status=400)
        session = AssistantSession.objects.filter(
            pk=int(session_id), user=request.user, studio=studio, org=request.org
        ).first()
        if session is None:
            return JsonResponse({"error": "Invalid assistant session."}, status=400)

    with transaction.atomic():
        pending = (
            SourceAccessRequest.objects.select_for_update()
            .filter(studio=studio, datasource=ds, requester=request.user, status=SourceAccessRequest.PENDING)
            .select_related("datasource")
            .first()
        )
        if pending is not None:
            payload = _serialize_access_request(pending, studio, approver_role=_approver_role_for(ds, studio, request.user))
            payload["already_pending"] = True
            return JsonResponse(payload, status=200)
        if SourceAccessRequest.objects.filter(studio=studio, requester=request.user, status=SourceAccessRequest.PENDING).count() >= _MAX_PENDING_REQUESTS_PER_USER_STUDIO:
            return JsonResponse({"error": "Too many pending access requests in this studio."}, status=429)
        try:
            with transaction.atomic():
                req = SourceAccessRequest.objects.create(
                    org=request.org, studio=studio, datasource=ds, requester=request.user,
                    session=session, reason=reason,
                )
        except IntegrityError:
            pending = SourceAccessRequest.objects.filter(
                studio=studio, datasource=ds, requester=request.user, status=SourceAccessRequest.PENDING
            ).select_related("datasource").get()
            payload = _serialize_access_request(pending, studio, approver_role=_approver_role_for(ds, studio, request.user))
            payload["already_pending"] = True
            return JsonResponse(payload, status=200)
        audit(
            request, "datasource.access_request.create", target=req,
            source_id=ds.pk, source_name=ds.name, scope=ds.scope, requester_id=request.user.pk,
        )
    return JsonResponse(
        _serialize_access_request(req, studio, approver_role=_approver_role_for(ds, studio, request.user)),
        status=201,
    )


@require_studio_role(roles.VIEWER)
@require_POST
@_session_only
def source_access_request_cancel(request, org_slug, studio_slug, request_id):
    with transaction.atomic():
        req = (
            SourceAccessRequest.objects.select_for_update()
            .select_related("datasource")
            .filter(pk=request_id, studio=request.studio, requester=request.user)
            .first()
        )
        if req is None:
            return JsonResponse({"error": "Access request not found."}, status=404)
        if req.status != SourceAccessRequest.PENDING:
            return JsonResponse({"error": "Only pending access requests can be cancelled."}, status=409)
        req.status = SourceAccessRequest.CANCELLED
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "decided_by", "decided_at"])
        audit(
            request, "datasource.access_request.cancel", target=req,
            source_id=req.datasource_id, source_name=req.datasource.name,
            requester_id=request.user.pk,
        )
    return JsonResponse(
        _serialize_access_request(req, request.studio, approver_role=_approver_role_for(req.datasource, request.studio, request.user)),
        status=200,
    )
