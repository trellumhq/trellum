"""Verify realistic commerce warehouse data consistency, scenarios, and SQL safety."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from apps.assistant.source_models import validate_relations
from apps.core.live_chat_review.realistic_warehouse import (
    COMMERCE_RELATIONS,
    generate_dataset,
)
from trellum.data.assistant_query import validate_query


def test_realistic_warehouse_scenarios_and_sql_compatibility():
    ref = date(2026, 11, 21)
    yesterday = ref - timedelta(days=1)
    ds = generate_dataset(reference_date=ref)

    # All 10 relations pass SourceReadGrant validation.
    validate_relations(list(COMMERCE_RELATIONS))
    assert len(COMMERCE_RELATIONS) == 10
    assert len(ds.orders) > 12000
    assert len(ds.order_items) > len(ds.orders)
    assert len(ds.payments) == len(ds.orders)

    # Scenario 1: Yesterday's completed revenue dropped sharply vs prior 7-day average,
    # driven by Adyen NL/DE failures + AeroPulse Pro stockout, while traffic stayed healthy.
    rev_by_day = defaultdict(Decimal)
    for row in ds.orders:
        order_date, status, net_rev = row[1], row[7], row[13]
        if status == "completed":
            rev_by_day[order_date] += net_rev

    prior_7 = [rev_by_day[yesterday - timedelta(days=i)] for i in range(1, 8)]
    avg_prior_7 = sum(prior_7) / Decimal(len(prior_7))
    drop_pct = (avg_prior_7 - rev_by_day[yesterday]) / avg_prior_7
    assert Decimal("0.18") <= drop_pct <= Decimal("0.50"), f"unexpected drop_pct={drop_pct:.3f}"

    adyen_nl_de_yday = [
        p for p in ds.payments
        if p[3] == yesterday and p[5] == "adyen" and p[4] in ("NL", "DE")
    ]
    adyen_failed = [p for p in adyen_nl_de_yday if p[8] in ("timeout", "error_5xx")]
    assert len(adyen_failed) / len(adyen_nl_de_yday) > 0.45

    sessions_by_day = defaultdict(int)
    for t in ds.daily_traffic:
        sessions_by_day[t[0]] += t[4]
    avg_sessions_7 = sum(sessions_by_day[yesterday - timedelta(days=i)] for i in range(1, 8)) / 7
    assert sessions_by_day[yesterday] >= avg_sessions_7 * 0.90

    # Flagship SKU-AUD-101 is out of stock.
    p101 = next(p for p in ds.products if p[0] == 101)
    assert p101[7] is False and p101[8] == 0

    # Scenario 2: Smart Thermostat v3 (204) drives firmware_issue refund spike in last 7 days.
    recent_refunds = [r for r in ds.refunds if r[3] >= ref - timedelta(days=7)]
    fw_204 = [r for r in recent_refunds if r[2] == 204 and r[8] == "firmware_issue"]
    assert len(fw_204) >= 15

    # Representative multi-table analyst SQL queries pass Trellum's assistant_query validator.
    sample_queries = [
        """
        SELECT o.order_date,
               COUNT(*) FILTER (WHERE o.status = 'completed') AS completed_orders,
               COUNT(*) FILTER (WHERE o.status = 'payment_failed') AS failed_orders,
               ROUND(SUM(o.net_revenue_eur), 2) AS net_revenue_eur
        FROM analytics.orders o
        WHERE o.order_date >= CURRENT_DATE - INTERVAL '14 days'
        GROUP BY o.order_date
        ORDER BY o.order_date DESC
        """,
        """
        SELECT p.payment_provider, p.country, p.status, p.failure_code,
               COUNT(*) AS attempts,
               ROUND(AVG(p.latency_ms), 0) AS avg_latency_ms,
               ROUND(SUM(p.amount_eur), 2) AS attempted_eur
        FROM analytics.payments p
        WHERE p.payment_date = CURRENT_DATE - INTERVAL '1 day'
        GROUP BY p.payment_provider, p.country, p.status, p.failure_code
        ORDER BY attempts DESC
        """,
        """
        SELECT pr.sku, pr.product_name, pr.category, r.reason,
               COUNT(*) AS refunds,
               ROUND(SUM(r.refund_amount_eur), 2) AS refund_eur
        FROM analytics.refunds r
        JOIN analytics.products pr ON pr.product_id = r.product_id
        WHERE r.refund_date >= CURRENT_DATE - INTERVAL '7 days'
        GROUP BY pr.sku, pr.product_name, pr.category, r.reason
        ORDER BY refund_eur DESC
        LIMIT 10
        """,
        """
        WITH rev AS (
            SELECT country, channel,
                   SUM(net_revenue_eur) AS revenue_eur,
                   SUM(gross_margin_eur) AS margin_eur,
                   SUM(discount_eur) AS discount_eur
            FROM analytics.orders
            WHERE status = 'completed'
              AND order_date >= CURRENT_DATE - INTERVAL '30 days'
            GROUP BY country, channel
        ),
        spend AS (
            SELECT country, channel, SUM(ad_spend_eur) AS ad_spend_eur
            FROM analytics.daily_traffic
            WHERE traffic_date >= CURRENT_DATE - INTERVAL '30 days'
            GROUP BY country, channel
        )
        SELECT r.channel,
               ROUND(SUM(r.revenue_eur), 2) AS revenue_eur,
               ROUND(SUM(r.margin_eur), 2) AS margin_eur,
               ROUND(SUM(COALESCE(s.ad_spend_eur, 0)), 2) AS ad_spend_eur,
               ROUND(SUM(r.margin_eur) - SUM(COALESCE(s.ad_spend_eur, 0)), 2) AS contribution_eur
        FROM rev r
        LEFT JOIN spend s ON s.country = r.country AND s.channel = r.channel
        GROUP BY r.channel
        ORDER BY contribution_eur DESC
        """,
    ]
    for q in sample_queries:
        normalized = validate_query(q, list(COMMERCE_RELATIONS))
        assert normalized.startswith("SELECT") or normalized.startswith("WITH")
