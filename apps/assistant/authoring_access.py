"""Trusted disclosure pins, independent of model arguments and transcript lifetime."""
from __future__ import annotations

import uuid

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from . import turns
from .models import AssistantSession

# Catalog context includes stable report identities as well as source reads.
# Keep a finite lineage without blocking ordinary studios with hundreds of reports.
MAX_PINS = 512
ERROR = "Private source context is unavailable or its inherited access changed."
LEGACY = "Private authoring needs a new conversation: earlier context has no durable authorization identities."


def merge(*lineages, limit=MAX_PINS):
    pins = {}
    for lineage in lineages:
        if not isinstance(lineage, (list, tuple)) or len(lineage) > limit:
            raise PermissionDenied("Private authoring context exceeds its authorization limit.")
        for pin in lineage:
            if (type(pin) is not dict or set(pin) != {"id", "policy"}
                    or type(pin["id"]) is not str or len(pin["id"]) > 80
                    or type(pin["policy"]) is not str or len(pin["policy"]) != 64):
                raise PermissionDenied(ERROR)
            key = pin["id"]
            if key in pins and pins[key] != pin["policy"]:
                raise PermissionDenied(ERROR)
            pins[key] = pin["policy"]
    if len(pins) > limit:
        raise PermissionDenied("Private authoring context exceeds its authorization limit.")
    return [{"id": key, "policy": pins[key]} for key in sorted(pins)]


def report_pin(report, *, source=False):
    from .work import digest
    return {"id": ("report-source:" if source else "report:") + str(report.pk),
            "policy": digest([report.pk, report.studio_id, report.slug, report.first_seen_at.isoformat()])}


def authorize(pins, *, studio, actor, session, limit=MAX_PINS):
    """Bulk metadata-only authority check for one bounded set of lineages."""
    from .source_access import grants_for, policy_fingerprint, validate_grant
    from .source_models import SourceQuery
    from apps.core.report_access import visible_reports, selected_report_access_block_reason, expiry_enforcement_block_reason
    from apps.core.request_access import actor_studio_access
    from apps.reports.models import Report
    from apps.orgs.models import OrgAssistantConfig
    pins = merge(pins, limit=limit)
    queries, grants, reports, needs_source = {}, {}, {}, False
    needs_studio_source = False
    try:
        for pin in pins:
            key = pin["id"]
            if key.startswith("grant:"):
                grants[int(key[6:])] = pin["policy"]
            elif key.startswith(("report:", "report-source:", "table:")):
                reports[key] = pin["policy"]
                int(key.split(":")[1])
                needs_source |= key.startswith("report-source:")
            elif key == "studio-source":
                from .work import digest
                if pin["policy"] != digest([studio.pk, studio.org_id]):
                    raise ValueError
                needs_source = True
                needs_studio_source = True
            else:
                queries[str(uuid.UUID(key))] = pin["policy"]
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied(ERROR) from None
    if needs_studio_source:
        # Studio-wide notes/registry may be replayed from durable history at
        # every provider round. A previous full-scope disclosure is no grant.
        from django.contrib.auth import get_user_model
        from apps.orgs.models import Organization
        from apps.studios.models import Studio
        current_actor = get_user_model().objects.filter(pk=getattr(actor, 'pk', None), is_active=True).first()
        if (current_actor is None
                or not Organization.objects.filter(pk=studio.org_id, is_active=True).exists()
                or not Studio.objects.filter(pk=studio.pk, org_id=studio.org_id).exists()
                or not actor_studio_access(current_actor, studio).full
                or session is not None and not AssistantSession.objects.filter(
                    pk=session.pk, user=current_actor, studio=studio, org_id=studio.org_id,
                    scope='full', report_id__isnull=True).exists()):
            raise PermissionDenied(ERROR)
    if queries:
        rows = list(SourceQuery.objects.filter(pk__in=queries, studio=studio, org_id=studio.org_id,
            user=actor, session=session, state=SourceQuery.SUCCEEDED).values("pk", "grant_id", "policy_fingerprint"))
        if len(rows) != len(queries):
            raise PermissionDenied(ERROR)
        for row in rows:
            expected = row["policy_fingerprint"]
            if queries[str(row["pk"])] != expected or (row["grant_id"] in grants and grants[row["grant_id"]] != expected):
                raise PermissionDenied(ERROR)
            grants[row["grant_id"]] = expected
    if grants:
        current = {g.pk: policy_fingerprint(validate_grant(g))
                   for g in grants_for(studio, actor, session=session).filter(pk__in=grants)}
        if current != grants:
            raise PermissionDenied(ERROR)
    if reports:
        # Current request access semantics, with a trusted session actor and no
        # bearer authority. One SQL scope resolution, never a per-row lookup.
        ids = {int(key.split(":")[1]) for key in reports}
        facts = actor_studio_access(actor, studio)
        rows = list(visible_reports(actor, Report.objects.filter(studio=studio, pk__in=ids),
            include_unavailable=facts.role == "admin").only(
                "id", "studio_id", "slug", "first_seen_at", "audience", "expires_at", "present_in_scan", "archived_in_scan",
                "last_built_at", "data_expired_at"))
        by_id = {row.pk: row for row in rows}
        source_ids = {int(key.split(":")[1]) for key in reports if key.startswith("report-source:")}
        if source_ids:
            from apps.reports.native_models import NativeReportArtifact
            from apps.reports.quarantine import QuarantineBusy, held_report_sources

            native_ids = set(NativeReportArtifact.objects.filter(
                report_id__in=source_ids, report__studio=studio,
            ).values_list("report_id", flat=True))
            non_native_slugs = [row.slug for row in rows if row.pk in source_ids and row.pk not in native_ids]
            if non_native_slugs:
                try:
                    if held_report_sources(studio, non_native_slugs):
                        raise PermissionDenied(ERROR)
                except QuarantineBusy:
                    raise PermissionDenied(ERROR) from None
        for key, policy in reports.items():
            row = by_id.get(int(key.split(":")[1]))
            if (row is None or not (row.present_in_scan or row.archived_in_scan)
                    or row.audience == Report.AUDIENCE_PRIVATE and selected_report_access_block_reason()
                    or row.expires_at is not None and expiry_enforcement_block_reason()):
                raise PermissionDenied(ERROR)
            if key.startswith("table:"):
                from .context_refs import _report_revision
                if not row.present_in_scan or row.data_expired_at is not None:
                    raise PermissionDenied(ERROR)
                current_policy = _report_revision(row)
            else:
                current_policy = report_pin(row, source=key.startswith("report-source:"))["policy"]
            if current_policy != policy:
                raise PermissionDenied(ERROR)
    if needs_source and not OrgAssistantConfig.objects.filter(org_id=studio.org_id, share_report_source=True).exists():
        raise PermissionDenied(ERROR)
    return pins


@transaction.atomic
def remember(toolbox, pins=(), *, blocked=""):
    """Called only at trusted disclosure sites, before content goes to a model.

    Unrepresentable context disables authoring, while ordinary assistant reads
    retain their existing behavior. The bounded reason contains no content.
    """
    session = getattr(toolbox, "session", None)
    if session is None or toolbox.actor is None:
        return
    from .work import lock_scope
    lock_scope()
    row = AssistantSession.objects.select_for_update().get(pk=session.pk)
    turns.boundary(toolbox)
    context = row.authoring_context
    if context is None:
        legacy = (row.transcript or (row.state or {}).get("_source_policies")
                  or (row.state or {}).get("_metric_reports") or row.private_work.exists())
        context = {"version": 1, "pins": [], "blocked": LEGACY if legacy else ""}
    try:
        context["pins"] = merge(context["pins"], pins)
    except (PermissionDenied, KeyError, TypeError):
        blocked = "Private authoring context exceeds its authorization limit or has conflicting identities."
    if blocked:
        context["blocked"] = blocked
    from . import storage
    storage.write(row, context=context, recovery=True)
    session.authoring_context = context


def inherited(toolbox):
    context = AssistantSession.objects.values_list("authoring_context", flat=True).get(pk=toolbox.session.pk)
    if not context or context.get("version") != 1:
        raise PermissionDenied(LEGACY)
    if context.get("blocked"):
        raise PermissionDenied(context["blocked"])
    return authorize(context["pins"], studio=toolbox.studio, actor=toolbox.actor, session=toolbox.session)


def reports_disclosed(toolbox, slugs, *, source=False):
    from apps.reports.models import Report
    if toolbox.session is None or toolbox.actor is None:
        return
    slugs = set(slugs)
    if len(slugs) > MAX_PINS:
        remember(toolbox, blocked="Private authoring context exceeds its authorization limit.")
        return
    rows = list(Report.objects.filter(studio=toolbox.studio, slug__in=slugs).only("id", "studio_id", "slug", "first_seen_at"))
    remember(toolbox, [report_pin(row, source=source) for row in rows],
             blocked="Private authoring context contains an unregistered report identity." if len(rows) != len(slugs) else "")
