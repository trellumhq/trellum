"""Privacy-preserving AI turn telemetry recording and org-wide analytics."""
from __future__ import annotations

import csv
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
import logging
import time

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Avg, Count, Max, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from apps.assistant.insights_models import AssistantTurnLog
from apps.assistant.models import CENT
from apps.assistant.source_models import SourceAccessRequest, SourceQuery
from apps.core.exports import csv_cell
from apps.core.limits import INLINE_LIMIT
from apps.runner.stats import Percentile

logger = logging.getLogger(__name__)

DAY_CHOICES = (7, 30, 90)
DEFAULT_DAYS = 30
PAGE_SIZE = 25
CSV_ROW_CAP = 50_000
MAX_TOOLS_PER_TURN = 25

PURPOSE_LABELS = {
    "workspace": "Workspace authoring",
    "report_qa": "Report questions",
    "portal": "Portal assistant",
    "legacy": "Studio chat",
}

KNOWN_ERROR_CODES = (
    "provider",
    "quota",
    "budget",
    "deadline",
    "cut_off",
    "metering",
    "turn_limit",
    "access_changed",
    "turn_cancelled",
    "client_disconnected",
    "unavailable",
    "new_conversation",
    "storage_limit",
    "storage_unavailable",
)

CSV_COLUMNS = (
    "timestamp",
    "request_id",
    "user",
    "studio",
    "purpose",
    "trigger",
    "provider",
    "model",
    "outcome",
    "response_mode",
    "error_code",
    "error_summary",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "tool_calls",
    "tool_errors",
    "tools",
    "review_rejections",
    "review_limited",
    "runtime",
)


def _clean_text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def parse_days(raw) -> int:
    text = str(raw or "").strip()
    for days in DAY_CHOICES:
        if text.lstrip("0") == str(days):
            return days
    return DEFAULT_DAYS


class TurnRecorder:
    """Accumulates metadata for one streaming turn without storing user content."""

    def __init__(
        self,
        *,
        org,
        studio,
        user,
        session,
        purpose: str,
        trigger: str,
        provider: str,
        model: str,
        runtime: str = "trellum",
        request_id: str = "",
    ):
        self.org = org
        self.studio = studio
        self.user = user
        self.session = session
        self.purpose = (purpose or "legacy")[:16]
        self.trigger = (trigger or "message")[:16]
        self.provider = (provider or "")[:32]
        self.model = (model or "")[:120]
        self.runtime = runtime
        self.request_id = (request_id or "")[:64]
        self._started = time.monotonic()
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.cost_usd = Decimal("0")
        self.tool_calls = 0
        self.tool_errors = 0
        self._tool_names: list[str] = []
        self._tool_seen: set[str] = set()
        self.done = False
        self.paused = False
        self.error_code = ""
        self.error_summary = ""
        self._finished = False
        self._provider_calls = 0
        self._table_logged = False

    def trace_provider(self, adapter):
        """One metadata-only record per pilot adapter attempt, including retries."""
        from .llm import _valid_usage

        def measured(*args, **kwargs):
            self._provider_calls += 1
            started = time.monotonic()
            finished = usage = None
            try:
                for event in adapter(*args, **kwargs):
                    if event.get("type") == "response":
                        finished = time.monotonic()
                        usage = _valid_usage(event.get("usage"))
                    yield event
            finally:
                end = finished if finished is not None else time.monotonic()
                counts = usage or {}
                logger.info(
                    "grounded_chat.provider_call call=%d duration_ms=%d outcome=%s "
                    "input_tokens=%s output_tokens=%s cache_read_tokens=%s cache_write_tokens=%s",
                    self._provider_calls, max(0, int((end - started) * 1000)),
                    "response" if finished is not None else "no_final_response",
                    counts.get("input_tokens", "unknown"), counts.get("output_tokens", "unknown"),
                    counts.get("cache_read_input_tokens", "unknown"), counts.get("cache_creation_input_tokens", "unknown"),
                    extra={"request_id": self.request_id},
                )
        return measured

    def first_table_ready(self, review, request_started):
        """Called after final access checks, immediately before flushing table text."""
        if (self._table_logged or not review.get("grounded_chat") or review.get("status") != "accepted"
                or review.get("mode") != "table"):
            return
        self._table_logged = True
        logger.info("grounded_chat.table_ready duration_ms=%d provider_calls=%d",
                    max(0, int((time.monotonic() - request_started) * 1000)), self._provider_calls,
                    extra={"request_id": self.request_id})

    def observe(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "usage":
            self.input_tokens += max(0, int(event.get("input_tokens") or 0))
            self.output_tokens += max(0, int(event.get("output_tokens") or 0))
            self.cache_read_tokens += max(0, int(event.get("cache_read") or 0))
            self.cache_write_tokens += max(0, int(event.get("cache_write") or 0))
            delta = event.get("cost_delta_usd")
            if delta is not None:
                try:
                    self.cost_usd += Decimal(str(delta)).quantize(CENT, rounding=ROUND_HALF_UP)
                except Exception:
                    pass
        elif kind == "tool_use":
            self.tool_calls = min(32767, self.tool_calls + 1)
            name = _clean_text(event.get("name"), 40)
            if name and name not in self._tool_seen and len(self._tool_names) < MAX_TOOLS_PER_TURN:
                self._tool_seen.add(name)
                self._tool_names.append(name)
        elif kind == "tool_result":
            if event.get("is_error"):
                self.tool_errors = min(32767, self.tool_errors + 1)
        elif kind in ("source_wait", "private_run_wait"):
            self.paused = True
        elif kind == "done":
            self.done = True
        elif kind == "error":
            # Never store raw ``detail``; ``message`` is already user-sanitized.
            self.record_error(event.get("code"), event.get("message"))

    def record_error(self, code: str | None, summary: str | None) -> None:
        self.error_code = _clean_text(code, 32) or "error"
        self.error_summary = _clean_text(summary, 240)

    def finish(self, session_state: dict | None = None) -> AssistantTurnLog | None:
        if self._finished:
            return None
        self._finished = True
        review = (session_state or {}).get("_answer_review") or {}
        try:
            review_rejections = min(32767, max(0, int(review.get("attempts") or 0)))
        except (TypeError, ValueError):
            review_rejections = 0
        review_limited = review.get("status") == "limited"
        response_mode = ("limited" if review_limited else _clean_text(review.get("mode"), 24))

        error_code = self.error_code
        error_summary = self.error_summary
        if review_limited and not error_summary:
            rejections = review.get("rejections") or []
            if rejections:
                error_summary = _clean_text(" | ".join(dict.fromkeys(str(r) for r in rejections[-2:])), 240)
        if error_code == "turn_cancelled":
            outcome = AssistantTurnLog.CANCELLED
        elif error_code:
            outcome = AssistantTurnLog.ERROR
        elif self.paused:
            outcome = AssistantTurnLog.PAUSED
        elif self.done:
            outcome = AssistantTurnLog.SUCCEEDED
        else:
            outcome = AssistantTurnLog.CANCELLED
            error_code = "client_disconnected"
            error_summary = "Stream closed before completion."

        duration_ms = max(0, int((time.monotonic() - self._started) * 1000))
        try:
            return AssistantTurnLog.objects.create(
                org=self.org,
                studio=self.studio,
                user=self.user,
                session=self.session,
                purpose=self.purpose,
                trigger=self.trigger,
                provider=self.provider,
                model=self.model,
                runtime=self.runtime,
                outcome=outcome,
                response_mode=response_mode,
                error_code=error_code,
                error_summary=error_summary,
                request_id=self.request_id,
                duration_ms=duration_ms,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cache_read_tokens=self.cache_read_tokens,
                cache_write_tokens=self.cache_write_tokens,
                cost_usd=max(Decimal("0"), self.cost_usd.quantize(CENT, rounding=ROUND_HALF_UP)),
                tool_calls=self.tool_calls,
                tool_errors=self.tool_errors,
                tool_names=self._tool_names,
                review_rejections=review_rejections,
                review_limited=review_limited,
            )
        except Exception:
            logger.warning("assistant: failed to record turn telemetry", exc_info=True)
            return None


def _top_tools(org_id: int, since) -> list[dict]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT tool, COUNT(*) AS uses
            FROM assistant_assistantturnlog,
                 LATERAL jsonb_array_elements_text(tool_names) AS tool
            WHERE org_id = %s AND created_at >= %s AND jsonb_typeof(tool_names) = 'array'
            GROUP BY tool
            ORDER BY uses DESC, tool ASC
            LIMIT 10
            """,
            [org_id, since],
        )
        return [{"tool": row[0], "uses": int(row[1])} for row in cursor.fetchall()]


def insights_summary(org, days: int, *, now=None) -> dict:
    """Compute bounded SQL telemetry and failure attention summaries for ``org``."""
    now = now or timezone.now()
    since = now - timedelta(days=days)
    base = AssistantTurnLog.objects.filter(org=org, created_at__gte=since)

    agg = base.aggregate(
        turns=Count("id"),
        succeeded=Count("id", filter=Q(outcome=AssistantTurnLog.SUCCEEDED)),
        paused=Count("id", filter=Q(outcome=AssistantTurnLog.PAUSED)),
        cancelled=Count("id", filter=Q(outcome=AssistantTurnLog.CANCELLED)),
        errors=Count("id", filter=Q(outcome=AssistantTurnLog.ERROR)),
        review_limited=Count("id", filter=Q(review_limited=True)),
        active_users=Count("user_id", distinct=True, filter=Q(user_id__isnull=False)),
        active_studios=Count("studio_id", distinct=True, filter=Q(studio_id__isnull=False)),
        avg_duration_ms=Avg("duration_ms"),
        p95_duration_ms=Percentile("duration_ms", 0.95),
        total_cost_usd=Coalesce(Sum("cost_usd"), Value(Decimal("0"))),
        input_tokens=Coalesce(Sum("input_tokens"), Value(0)),
        output_tokens=Coalesce(Sum("output_tokens"), Value(0)),
        cache_read_tokens=Coalesce(Sum("cache_read_tokens"), Value(0)),
    )
    turns = agg["turns"] or 0
    errors = agg["errors"] or 0
    error_rate_pct = round((errors / turns) * 100, 1) if turns else 0.0

    error_breakdown = list(
        base.filter(Q(outcome=AssistantTurnLog.ERROR) | ~Q(error_code=""))
        .exclude(error_code="")
        .values("error_code")
        .annotate(count=Count("id"), latest_at=Max("created_at"))
        .order_by("-count", "error_code")[:8]
    )

    sq_base = SourceQuery.objects.filter(org=org, accepted_at__gte=since)
    sq_failed_qs = sq_base.filter(state__in=(SourceQuery.FAILED, SourceQuery.UNCONFIRMED))
    failed_source_count = sq_failed_qs.count()
    latest_msg = Subquery(
        sq_failed_qs.filter(
            grant__datasource_id=OuterRef("grant__datasource_id"),
            studio_id=OuterRef("studio_id"),
        )
        .order_by("-accepted_at", "-id")
        .values("message")[:1]
    )
    failing_sources = list(
        sq_failed_qs.values(
            "grant__datasource_id",
            "grant__datasource__name",
            "grant__datasource__type",
            "studio__slug",
            "studio__name",
        )
        .annotate(failures=Count("id"), latest_at=Max("accepted_at"), latest_message=latest_msg)
        .order_by("-failures", "-latest_at")[:6]
    )

    pending_qs = SourceAccessRequest.objects.filter(org=org, status=SourceAccessRequest.PENDING)
    pending_access_count = pending_qs.count()
    pending_access_items = list(
        pending_qs.values(
            "studio__slug",
            "studio__name",
            "datasource__name",
            "datasource__type",
        )
        .annotate(requests=Count("id"), latest_at=Max("created_at"))
        .order_by("-requests", "-latest_at")[:8]
    )

    daily_raw = list(
        base.annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(
            turns=Count("id"),
            errors=Count("id", filter=Q(outcome=AssistantTurnLog.ERROR)),
            cost_usd=Coalesce(Sum("cost_usd"), Value(Decimal("0"))),
        )
        .order_by("day")[:91]
    )
    max_daily = max((row["turns"] for row in daily_raw), default=1) or 1
    daily_series = [
        {
            "day": row["day"],
            "turns": row["turns"],
            "errors": row["errors"],
            "cost_usd": row["cost_usd"],
            "pct": max(4, round((row["turns"] / max_daily) * 100)) if row["turns"] else 0,
        }
        for row in daily_raw
    ]

    by_studio = list(
        base.filter(studio__isnull=False)
        .values("studio__slug", "studio__name")
        .annotate(
            turns=Count("id"),
            users=Count("user_id", distinct=True, filter=Q(user_id__isnull=False)),
            errors=Count("id", filter=Q(outcome=AssistantTurnLog.ERROR)),
            avg_duration_ms=Avg("duration_ms"),
            cost_usd=Coalesce(Sum("cost_usd"), Value(Decimal("0"))),
        )
        .order_by("-turns", "studio__slug")[:10]
    )

    by_purpose_raw = list(
        base.values("purpose")
        .annotate(
            turns=Count("id"),
            errors=Count("id", filter=Q(outcome=AssistantTurnLog.ERROR)),
            cost_usd=Coalesce(Sum("cost_usd"), Value(Decimal("0"))),
        )
        .order_by("-turns", "purpose")
    )
    by_purpose = [
        {
            "purpose": row["purpose"],
            "label": PURPOSE_LABELS.get(row["purpose"], row["purpose"] or "Other"),
            "turns": row["turns"],
            "errors": row["errors"],
            "cost_usd": row["cost_usd"],
        }
        for row in by_purpose_raw
    ]

    by_response_mode = list(
        base.exclude(response_mode="")
        .values("response_mode")
        .annotate(count=Count("id"))
        .order_by("-count", "response_mode")[:8]
    )

    top_sources = list(
        sq_base.values(
            "grant__datasource_id",
            "grant__datasource__name",
            "grant__datasource__type",
            "studio__slug",
            "studio__name",
        )
        .annotate(
            total=Count("id"),
            succeeded=Count("id", filter=Q(state=SourceQuery.SUCCEEDED)),
            failed=Count("id", filter=Q(state__in=(SourceQuery.FAILED, SourceQuery.UNCONFIRMED))),
        )
        .order_by("-total", "grant__datasource__name")[:10]
    )

    needs_attention = bool(
        errors or agg["review_limited"] or failed_source_count or pending_access_count
    )

    return {
        "since": since,
        "turns": turns,
        "succeeded": agg["succeeded"] or 0,
        "paused": agg["paused"] or 0,
        "cancelled": agg["cancelled"] or 0,
        "errors": errors,
        "review_limited": agg["review_limited"] or 0,
        "error_rate_pct": error_rate_pct,
        "active_users": agg["active_users"] or 0,
        "active_studios": agg["active_studios"] or 0,
        "avg_duration_ms": round(float(agg["avg_duration_ms"])) if agg["avg_duration_ms"] is not None else None,
        "p95_duration_ms": round(float(agg["p95_duration_ms"])) if agg["p95_duration_ms"] is not None else None,
        "total_cost_usd": agg["total_cost_usd"] or Decimal("0"),
        "input_tokens": agg["input_tokens"] or 0,
        "output_tokens": agg["output_tokens"] or 0,
        "cache_read_tokens": agg["cache_read_tokens"] or 0,
        "error_breakdown": error_breakdown,
        "failed_source_count": failed_source_count,
        "failing_sources": failing_sources,
        "pending_access_count": pending_access_count,
        "pending_access_items": pending_access_items,
        "needs_attention": needs_attention,
        "daily_series": daily_series,
        "by_studio": by_studio,
        "by_purpose": by_purpose,
        "by_response_mode": by_response_mode,
        "top_sources": top_sources,
        "top_tools": _top_tools(org.pk, since),
    }


def apply_turn_filters(request, qs):
    """Filter ``AssistantTurnLog`` rows via composable GET parameters."""
    studio = (request.GET.get("studio") or "").strip()[:80]
    raw_user = (request.GET.get("user") or "").strip()
    purpose = (request.GET.get("purpose") or "").strip()[:16]
    outcome = (request.GET.get("outcome") or "").strip()[:24]
    error_code = (request.GET.get("error_code") or "").strip()[:32]
    q = (request.GET.get("q") or "").strip()[:120]

    if studio:
        qs = qs.filter(studio__slug=studio)
    user_id = raw_user if raw_user.isascii() and raw_user.isdigit() and len(raw_user) <= 18 else ""
    if user_id:
        qs = qs.filter(user_id=int(user_id))
    if purpose in PURPOSE_LABELS:
        qs = qs.filter(purpose=purpose)
    if outcome == "review_limited":
        qs = qs.filter(review_limited=True)
    elif outcome in {
        AssistantTurnLog.SUCCEEDED,
        AssistantTurnLog.PAUSED,
        AssistantTurnLog.CANCELLED,
        AssistantTurnLog.ERROR,
    }:
        qs = qs.filter(outcome=outcome)
    if error_code:
        qs = qs.filter(error_code=error_code)
    if q:
        qs = qs.filter(
            Q(request_id__icontains=q)
            | Q(model__icontains=q)
            | Q(provider__icontains=q)
            | Q(error_code__icontains=q)
            | Q(error_summary__icontains=q)
        )

    applied = {
        "studio": studio,
        "user": user_id,
        "purpose": purpose if purpose in PURPOSE_LABELS else "",
        "outcome": outcome,
        "error_code": error_code,
        "q": q,
    }
    return qs, applied


def filter_choices(org) -> dict:
    """Return bounded dropdown choices (up to INLINE_LIMIT) for the insights filter bar."""
    from apps.studios.models import Studio

    User = get_user_model()
    raw_studios = list(
        Studio.objects.filter(org=org).order_by("name", "slug").values_list("slug", "name")[: INLINE_LIMIT + 1]
    )
    studios = raw_studios[:INLINE_LIMIT]

    raw_users = list(
        User.objects.filter(org_memberships__org=org)
        .distinct()
        .order_by("email", "pk")
        .values_list("pk", "email")[: INLINE_LIMIT + 1]
    )
    users = raw_users[:INLINE_LIMIT]

    since_90 = timezone.now() - timedelta(days=90)
    observed_codes = set(
        AssistantTurnLog.objects.filter(org=org, created_at__gte=since_90)
        .exclude(error_code="")
        .values_list("error_code", flat=True)
        .distinct()[:30]
    )
    ordered_codes = list(KNOWN_ERROR_CODES)
    for code in sorted(observed_codes):
        if code not in KNOWN_ERROR_CODES:
            ordered_codes.append(code)

    return {
        "studios": studios,
        "studios_truncated": len(raw_studios) > INLINE_LIMIT,
        "users": users,
        "users_truncated": len(raw_users) > INLINE_LIMIT,
        "purposes": list(PURPOSE_LABELS.items()),
        "error_codes": ordered_codes,
    }


class _Echo:
    def write(self, value):
        return value


def csv_rows(org, pks: list[int], chunk_size: int = 1000):
    """Stream turn-log rows in bounded chunks with CSV formula neutralization."""
    writer = csv.writer(_Echo())
    yield writer.writerow(CSV_COLUMNS)
    for start in range(0, len(pks), chunk_size):
        chunk = pks[start : start + chunk_size]
        by_pk = {
            row.pk: row
            for row in AssistantTurnLog.objects.filter(org=org, pk__in=chunk).order_by().select_related(
                "user", "studio"
            ).only("user__email", "studio__slug", "created_at", "tool_names",
                   *(name for name in CSV_COLUMNS if name not in {"timestamp", "user", "studio", "tools"}))
        }
        for pk in chunk:
            row = by_pk.get(pk)
            if row is None:
                continue
            yield writer.writerow([
                row.created_at.isoformat(),
                csv_cell(row.request_id),
                csv_cell(row.user.email if row.user_id else ""),
                csv_cell(row.studio.slug if row.studio_id else ""),
                csv_cell(row.purpose),
                csv_cell(row.trigger),
                csv_cell(row.provider),
                csv_cell(row.model),
                csv_cell(row.outcome),
                csv_cell(row.response_mode),
                csv_cell(row.error_code),
                csv_cell(row.error_summary),
                row.duration_ms,
                row.input_tokens,
                row.output_tokens,
                row.cache_read_tokens,
                row.cache_write_tokens,
                str(row.cost_usd),
                row.tool_calls,
                row.tool_errors,
                csv_cell(",".join(row.tool_names or [])),
                row.review_rejections,
                "true" if row.review_limited else "false",
                _csv_cell(row.runtime or "trellum"),
            ])
