"""Organization-wide AI assistant insights, health monitoring, and CSV export."""
from __future__ import annotations

from datetime import timedelta

from django.core.paginator import Paginator
from django.http import StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.assistant.insights import (
    CSV_ROW_CAP,
    DAY_CHOICES,
    PAGE_SIZE,
    PURPOSE_LABELS,
    apply_turn_filters,
    csv_rows,
    filter_choices,
    insights_summary,
    parse_days,
)
from apps.assistant.insights_models import AssistantTurnLog
from apps.core import roles
from apps.core.audit import audit
from apps.core.exports import unaudited_export
from apps.core.permissions import require_org_role


def _fmt_ms(ms: int | float | None) -> str:
    if ms is None:
        return "—"
    value = int(round(float(ms)))
    if value < 1000:
        return f"{value} ms"
    return f"{value / 1000:.1f} s"


def _page_number(raw) -> int:
    text = str(raw or "1").strip()
    if text.isascii() and text.isdigit() and len(text) <= 9:
        return max(1, int(text))
    return 1


@require_GET
@require_org_role(roles.ORG_ADMIN)
def ai_insights(request, org_slug):  # noqa: ARG001
    """Show privacy-preserving AI usage, latency, cost, and failure telemetry."""
    org = request.org
    days = parse_days(request.GET.get("days"))
    summary = insights_summary(org, days)
    summary["avg_latency_label"] = _fmt_ms(summary["avg_duration_ms"])
    summary["p95_latency_label"] = _fmt_ms(summary["p95_duration_ms"])
    for studio_row in summary["by_studio"]:
        studio_row["avg_latency_label"] = _fmt_ms(studio_row["avg_duration_ms"])

    base_qs = (
        AssistantTurnLog.objects.filter(org=org, created_at__gte=summary["since"])
        .select_related("user", "studio")
        .order_by("-created_at", "-id")
    )
    filtered_qs, applied = apply_turn_filters(request, base_qs)
    page = Paginator(filtered_qs, PAGE_SIZE).get_page(_page_number(request.GET.get("page")))
    for row in page.object_list:
        row.duration_label = _fmt_ms(row.duration_ms)
        row.purpose_label = PURPOSE_LABELS.get(row.purpose, row.purpose or "Other")

    choices = filter_choices(org)
    outcome_pills = [
        ("error", "Errors", summary["errors"]),
        ("succeeded", "Succeeded", summary["succeeded"]),
        ("paused", "Paused", summary["paused"]),
        ("cancelled", "Cancelled", summary["cancelled"]),
        ("review_limited", "Review limited", summary["review_limited"]),
    ]

    any_filter_active = any(applied.values())
    return render(
        request,
        "orgs/ai_insights.html",
        {
            "org": org,
            "days": days,
            "day_choices": DAY_CHOICES,
            "summary": summary,
            "page": page,
            "applied": applied,
            "choices": choices,
            "outcome_pills": outcome_pills,
            "any_filter_active": any_filter_active,
            "is_operator": request.user.is_superuser,
        },
    )


@require_GET
@require_org_role(roles.ORG_ADMIN)
def ai_insights_export_csv(request, org_slug):  # noqa: ARG001
    """Stream filtered AI turn telemetry rows (metadata only) as CSV."""
    org = request.org
    days = parse_days(request.GET.get("days"))
    since = timezone.now() - timedelta(days=days)
    base_qs = AssistantTurnLog.objects.filter(org=org, created_at__gte=since)
    filtered_qs, applied = apply_turn_filters(request, base_qs)
    pks = list(filtered_qs.order_by("-created_at", "-id").values_list("pk", flat=True)[:CSV_ROW_CAP])

    if audit(
        request,
        "assistant.insights.export",
        org=org,
        days=days,
        filters={k: v for k, v in applied.items() if v},
        row_count=len(pks),
    ) is None:
        return unaudited_export()
    response = StreamingHttpResponse(csv_rows(org, pks), content_type="text/csv")
    response["Cache-Control"] = "private, no-store"
    response["Content-Disposition"] = 'attachment; filename="ai-insights.csv"'
    return response
