"""Realistic European e-commerce analytics warehouse for live usability testing.

Populates a dedicated PostgreSQL database (`commerce_warehouse`, schema `analytics`)
inside the disposable live-review warehouse instance with 90 days of internally
consistent business data anchored to `reference_date` (default: today, so
"yesterday" is the latest full completed day).

Built-in, cross-table root-cause scenarios:
1. Yesterday's revenue drop (~34% below 7-day baseline):
   - Primary (~75-80%): Adyen 3DS2 & iDEAL gateway timeout incident in NL and DE
     from 09:15 to 18:40 UTC after checkout-service v4.18.2 deploy
     (visible across `orders`, `payments`, `checkout_incidents`, `support_tickets`,
     while `daily_traffic` sessions and checkout starts remain healthy).
   - Secondary (~20-25%): Flagship SKU `AeroPulse Pro ANC Headphones` (SKU-AUD-101)
     ran out of stock the evening prior (`products.in_stock = false`, `stock_level = 0`),
     reducing completed Audio orders even on healthy payment providers.
2. Last-7-day refund spike in Smart Home:
   - `LumaSense Smart Thermostat v3` (SKU-SMH-204) refund rate jumps sharply with
     `reason = 'firmware_issue'` and matching `product_defect` support tickets
     after firmware v2.4.0 broke HomeKit pairing.
3. Marketing channel profitability divergence:
   - Paid Social (`Q4_SOCIAL_RETARGET_FR_UK`) drives high sessions & ad spend with
     heavy `PROMO20` discounting and poor contribution margin, while Email
     (`VIP_EARLY_ACCESS_NOV`) and Brand Paid Search (`BRAND_DE_NL_Q4`) deliver
     strong ROAS and repeat-customer margin.
4. Recent iOS app checkout incident (10-12 days ago):
   - `ios_app` conversion drops for 3 days during an Apple Pay sheet crash
     (logged in `checkout_incidents` as sev2) and recovers after v6.4.1 hotfix.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import os
import random
import time as time_mod

COMMERCE_DB = "commerce_warehouse"
COMMERCE_SCHEMA = "analytics"
COMMERCE_PORT = 5544
COMMERCE_RO_USER = "commerce_ro"
COMMERCE_RO_PASSWORD = "commerce-ro-password-315"
COMMERCE_SOURCE_NAME = "commerce_warehouse"

COMMERCE_RELATIONS = [
    f"{COMMERCE_SCHEMA}.customers",
    f"{COMMERCE_SCHEMA}.products",
    f"{COMMERCE_SCHEMA}.orders",
    f"{COMMERCE_SCHEMA}.order_items",
    f"{COMMERCE_SCHEMA}.payments",
    f"{COMMERCE_SCHEMA}.refunds",
    f"{COMMERCE_SCHEMA}.daily_traffic",
    f"{COMMERCE_SCHEMA}.marketing_campaigns",
    f"{COMMERCE_SCHEMA}.checkout_incidents",
    f"{COMMERCE_SCHEMA}.support_tickets",
]

COUNTRIES = ("NL", "DE", "BE", "FR", "UK")
COUNTRY_WEIGHTS = {"NL": 0.28, "DE": 0.30, "BE": 0.12, "FR": 0.16, "UK": 0.14}
CHANNELS = ("direct", "organic_search", "paid_search", "paid_social", "email", "partner")
TRAFFIC_CHANNELS = ("direct", "organic_search", "paid_search", "paid_social", "email")
DEVICES = ("desktop", "mobile_web", "ios_app", "android_app")

# (product_id, sku, name, category, brand, price_eur, cost_eur, base_weight, in_stock, stock_level, launch_offset_days)
PRODUCT_CATALOG = [
    (101, "SKU-AUD-101", "AeroPulse Pro ANC Headphones", "Audio", "AeroPulse", "289.00", "118.00", 14.0, False, 0, 220),
    (102, "SKU-AUD-102", "AeroPulse Studio Monitor Earbuds", "Audio", "AeroPulse", "149.00", "58.00", 7.0, True, 412, 180),
    (103, "SKU-AUD-103", "NordSound Bar Mini", "Audio", "NordSound", "219.00", "96.00", 4.5, True, 168, 260),
    (104, "SKU-AUD-104", "NordSound Portable Speaker S2", "Audio", "NordSound", "119.00", "46.00", 6.0, True, 320, 140),
    (105, "SKU-AUD-105", "ClearVoice USB-C Podcast Mic", "Audio", "ClearVoice", "129.00", "52.00", 3.5, True, 205, 190),
    (106, "SKU-AUD-106", "AeroPulse Travel Case", "Audio", "AeroPulse", "39.00", "11.00", 4.0, True, 890, 220),
    (107, "SKU-AUD-107", "NordSound Vinyl Preamp", "Audio", "NordSound", "169.00", "74.00", 2.0, True, 94, 310),
    (108, "SKU-AUD-108", "ClearVoice Desk Boom Arm", "Audio", "ClearVoice", "69.00", "24.00", 2.5, True, 260, 200),
    (201, "SKU-SMH-201", "LumaSense LED Strip Kit 5m", "Smart Home", "LumaSense", "79.00", "29.00", 6.0, True, 510, 300),
    (202, "SKU-SMH-202", "LumaSense Smart Plug 4-Pack", "Smart Home", "LumaSense", "59.00", "21.00", 7.5, True, 740, 340),
    (203, "SKU-SMH-203", "LumaSense Indoor Air Monitor", "Smart Home", "LumaSense", "139.00", "57.00", 4.0, True, 215, 160),
    (204, "SKU-SMH-204", "LumaSense Smart Thermostat v3", "Smart Home", "LumaSense", "199.00", "82.00", 9.0, True, 290, 95),
    (205, "SKU-SMH-205", "VaultLock Smart Deadbolt EU", "Smart Home", "VaultLock", "249.00", "108.00", 3.2, True, 128, 210),
    (206, "SKU-SMH-206", "VaultLock Video Doorbell Pro", "Smart Home", "VaultLock", "189.00", "81.00", 4.2, True, 174, 150),
    (207, "SKU-SMH-207", "LumaSense Motion Sensor Twin", "Smart Home", "LumaSense", "49.00", "17.00", 5.0, True, 610, 280),
    (208, "SKU-SMH-208", "LumaSense Hub Bridge Matter", "Smart Home", "LumaSense", "89.00", "35.00", 3.5, True, 340, 120),
    (301, "SKU-WRB-301", "StridePulse GPS Running Watch", "Wearables", "StridePulse", "279.00", "122.00", 5.5, True, 185, 200),
    (302, "SKU-WRB-302", "StridePulse Fitness Band Lite", "Wearables", "StridePulse", "89.00", "34.00", 6.5, True, 430, 250),
    (303, "SKU-WRB-303", "StridePulse Smart Ring Titanium", "Wearables", "StridePulse", "319.00", "134.00", 3.8, True, 112, 70),
    (304, "SKU-WRB-304", "StridePulse Heart Rate Chest Strap", "Wearables", "StridePulse", "79.00", "28.00", 3.5, True, 310, 290),
    (305, "SKU-WRB-305", "StridePulse Nylon Sport Band", "Wearables", "StridePulse", "34.00", "9.00", 5.0, True, 920, 240),
    (306, "SKU-WRB-306", "StridePulse Charging Dock", "Wearables", "StridePulse", "44.00", "14.00", 3.0, True, 530, 210),
    (401, "SKU-WRK-401", "KeyCraft 75% Mechanical Keyboard", "Workstation", "KeyCraft", "169.00", "68.00", 6.0, True, 245, 270),
    (402, "SKU-WRK-402", "KeyCraft Ergonomic Wireless Mouse", "Workstation", "KeyCraft", "99.00", "36.00", 6.5, True, 380, 260),
    (403, "SKU-WRK-403", "DockPro Thunderbolt 4 Hub", "Workstation", "DockPro", "229.00", "98.00", 4.5, True, 152, 190),
    (404, "SKU-WRK-404", "DockPro 4K Webcam AutoFrame", "Workstation", "DockPro", "149.00", "61.00", 4.0, True, 210, 175),
    (405, "SKU-WRK-405", "ErgoLift Aluminum Laptop Stand", "Workstation", "ErgoLift", "64.00", "21.00", 5.0, True, 490, 320),
    (406, "SKU-WRK-406", "ErgoLift Monitor Light Bar", "Workstation", "ErgoLift", "89.00", "33.00", 4.5, True, 315, 220),
    (407, "SKU-WRK-407", "KeyCraft Wool Desk Mat XL", "Workstation", "KeyCraft", "49.00", "15.00", 4.5, True, 640, 280),
    (408, "SKU-WRK-408", "DockPro Dual Monitor Arm", "Workstation", "DockPro", "139.00", "56.00", 3.0, True, 134, 240),
    (501, "SKU-ACC-501", "VoltCore GaN 100W Charger", "Accessories", "VoltCore", "69.00", "24.00", 8.0, True, 780, 300),
    (502, "SKU-ACC-502", "VoltCore 20000mAh Power Bank", "Accessories", "VoltCore", "89.00", "35.00", 6.5, True, 460, 250),
    (503, "SKU-ACC-503", "VoltCore Braided USB-C Cable 2m", "Accessories", "VoltCore", "24.00", "6.00", 9.0, True, 1450, 360),
    (504, "SKU-ACC-504", "VoltCore MagSafe Travel Stand", "Accessories", "VoltCore", "54.00", "18.00", 4.5, True, 520, 160),
    (505, "SKU-ACC-505", "NomadTech 14-inch Laptop Sleeve", "Accessories", "NomadTech", "49.00", "16.00", 4.5, True, 410, 230),
    (506, "SKU-ACC-506", "NomadTech Tech Organizer Pouch", "Accessories", "NomadTech", "39.00", "12.00", 5.0, True, 590, 210),
]


@dataclass
class WarehouseDataset:
    reference_date: date
    customers: list[tuple]
    products: list[tuple]
    orders: list[tuple]
    order_items: list[tuple]
    payments: list[tuple]
    refunds: list[tuple]
    daily_traffic: list[tuple]
    marketing_campaigns: list[tuple]
    checkout_incidents: list[tuple]
    support_tickets: list[tuple]


def _pick_weighted(rng: random.Random, items, weights):
    return rng.choices(items, weights=weights, k=1)[0]


def _money(val: float) -> Decimal:
    return Decimal(f"{val:.2f}")


def generate_dataset(reference_date: date | None = None, *, days: int = 90) -> WarehouseDataset:
    """Deterministically generate 90 days of coherent commerce data up to reference_date."""
    ref = reference_date or date.today()
    yesterday = ref - timedelta(days=1)
    start_date = ref - timedelta(days=days - 1)
    rng = random.Random(20261121)

    # 1. Products
    products = []
    prod_map = {}
    for row in PRODUCT_CATALOG:
        pid, sku, name, cat, brand, price, cost, weight, in_stock, stock_lvl, launch_off = row
        launched = ref - timedelta(days=launch_off)
        products.append((
            pid, sku, name, cat, brand,
            Decimal(price), Decimal(cost), in_stock, stock_lvl, launched,
        ))
        prod_map[pid] = {
            "id": pid, "sku": sku, "name": name, "category": cat,
            "price": Decimal(price), "cost": Decimal(cost), "weight": weight,
        }
    prod_ids = [p[0] for p in products]
    prod_weights_normal = [prod_map[pid]["weight"] for pid in prod_ids]
    prod_weights_no_101 = [0.0 if pid == 101 else prod_map[pid]["weight"] for pid in prod_ids]

    # 2. Customers (~2,600)
    customers = []
    cust_by_country: dict[str, list[tuple[int, str, str]]] = {c: [] for c in COUNTRIES}
    for cid in range(10001, 12601):
        country = _pick_weighted(rng, COUNTRIES, [COUNTRY_WEIGHTS[c] for c in COUNTRIES])
        seg = _pick_weighted(rng, ("consumer", "pro", "enterprise"), (0.76, 0.19, 0.05))
        acq = _pick_weighted(
            rng,
            CHANNELS,
            (0.22, 0.25, 0.20, 0.17, 0.10, 0.06),
        )
        tier = _pick_weighted(rng, ("new", "returning", "vip"), (0.48, 0.37, 0.15))
        age_days = rng.randint(1, 540)
        created_at = datetime.combine(
            ref - timedelta(days=age_days),
            time(rng.randint(7, 22), rng.randint(0, 59)),
            tzinfo=timezone.utc,
        )
        customers.append((cid, created_at, country, seg, acq, tier))
        cust_by_country[country].append((cid, seg, tier))

    # 3. Marketing campaigns (14 campaigns across the 90-day window)
    marketing_campaigns = [
        (1, "BRAND_DE_NL_Q4", "paid_search", "DE", None, start_date, ref + timedelta(days=30), _money(920), "active"),
        (2, "BRAND_NL_EXACT_Q4", "paid_search", "NL", None, start_date, ref + timedelta(days=30), _money(780), "active"),
        (3, "NONBRAND_AUDIO_EU", "paid_search", "DE", "AUDIO10", start_date + timedelta(days=15), ref + timedelta(days=15), _money(640), "active"),
        (4, "Q4_SOCIAL_RETARGET_FR_UK", "paid_social", "FR", "PROMO20", ref - timedelta(days=35), ref + timedelta(days=15), _money(1850), "active"),
        (5, "Q4_SOCIAL_PROSPECT_UK", "paid_social", "UK", "PROMO20", ref - timedelta(days=35), ref + timedelta(days=15), _money(1650), "active"),
        (6, "Q4_SOCIAL_BROAD_DE", "paid_social", "DE", "SAVE15", ref - timedelta(days=45), ref + timedelta(days=10), _money(1200), "active"),
        (7, "VIP_EARLY_ACCESS_NOV", "email", "NL", "VIP10", ref - timedelta(days=14), ref + timedelta(days=7), _money(140), "active"),
        (8, "VIP_EARLY_ACCESS_DE", "email", "DE", "VIP10", ref - timedelta(days=14), ref + timedelta(days=7), _money(160), "active"),
        (9, "AUTUMN_WINBACK_EU", "email", "BE", "WELCOME10", ref - timedelta(days=50), ref - timedelta(days=15), _money(110), "completed"),
        (10, "BACK_TO_WORK_DESK", "paid_search", "NL", "DESK10", start_date, start_date + timedelta(days=35), _money(540), "completed"),
        (11, "SMART_HOME_BUNDLE_OCT", "paid_social", "NL", "HOME15", ref - timedelta(days=55), ref - timedelta(days=20), _money(760), "completed"),
        (12, "AFFILIATE_TECH_REVIEWS", "partner", "DE", None, start_date, ref + timedelta(days=30), _money(420), "active"),
        (13, "AFFILIATE_RUNNERS_EU", "partner", "UK", None, start_date + timedelta(days=10), ref + timedelta(days=20), _money(310), "active"),
        (14, "ORGANIC_SEO_HUB", "organic_search", "NL", None, start_date, ref + timedelta(days=60), _money(0), "active"),
    ]

    # 4. Checkout & operational incidents (10 realistic incidents, incl. yesterday's Sev1 + iOS Sev2)
    ios_start = ref - timedelta(days=11)
    ios_end = ref - timedelta(days=9)
    thermostat_fw_day = ref - timedelta(days=6)
    stockout_day = ref - timedelta(days=2)

    def _ts(d: date, hh: int, mm: int) -> datetime:
        return datetime.combine(d, time(hh, mm), tzinfo=timezone.utc)

    checkout_incidents = [
        (1, _ts(start_date + timedelta(days=8), 9, 10), _ts(start_date + timedelta(days=8), 9, 55),
         start_date + timedelta(days=8), "sev3", "search-index", "ALL", None,
         "Elevated autocomplete latency on product search",
         "Elasticsearch shard rebalance during morning traffic ramp"),
        (2, _ts(start_date + timedelta(days=21), 14, 20), _ts(start_date + timedelta(days=21), 15, 30),
         start_date + timedelta(days=21), "sev2", "payments-paypal", "FR", "paypal",
         "Intermittent PayPal express checkout errors in France",
         "Upstream PayPal EU token endpoint TLS handshake retries"),
        (3, _ts(start_date + timedelta(days=36), 6, 0), _ts(start_date + timedelta(days=36), 7, 15),
         start_date + timedelta(days=36), "sev3", "shipping-rates", "BE", None,
         "PostNL carrier rate lookup fallback to flat rate",
         "Carrier API maintenance window extended 45 minutes"),
        (4, _ts(start_date + timedelta(days=52), 18, 40), _ts(start_date + timedelta(days=52), 19, 35),
         start_date + timedelta(days=52), "sev3", "promo-engine", "UK", None,
         "Promo code validation delay on UK mobile web",
         "Redis connection pool saturation after email blast"),
        (5, _ts(ref - timedelta(days=25), 10, 5), _ts(ref - timedelta(days=25), 11, 20),
         ref - timedelta(days=25), "sev2", "payments-klarna", "DE", "klarna",
         "Klarna Pay Later widget failed to render for DE sessions",
         "CSP header update blocked Klarna EU CDN subdomain"),
        (6, _ts(ios_start, 8, 30), _ts(ios_end, 16, 45),
         ios_start, "sev2", "ios-checkout", "ALL", "stripe",
         "iOS app v6.4.0 Apple Pay sheet crash on iOS 18.2",
         "Regression in PassKit payment sheet callback; fixed in iOS app v6.4.1"),
        (7, _ts(thermostat_fw_day, 7, 0), _ts(ref - timedelta(days=2), 19, 0),
         thermostat_fw_day, "sev2", "device-firmware", "ALL", None,
         "LumaSense Smart Thermostat v3 firmware v2.4.0 broke HomeKit pairing",
         "Matter/HomeKit BLE commissioning regression triggered elevated defects and returns"),
        (8, _ts(stockout_day, 20, 30), None,
         stockout_day, "sev3", "inventory-fulfilment", "ALL", None,
         "AeroPulse Pro ANC Headphones (SKU-AUD-101) stockout across EU warehouse",
         "Container replenishment delayed at Rotterdam port; restock ETA next week"),
        (9, _ts(yesterday, 9, 15), _ts(yesterday, 18, 40),
         yesterday, "sev1", "checkout-adyen", "NL", "adyen",
         "Adyen iDEAL & 3DS2 payment timeouts in NL and DE after checkout-service v4.18.2 deploy",
         "Connection pool timeout misconfigured to 1200ms in checkout-service v4.18.2 caused Adyen 3DS2/iDEAL gateway timeouts; rolled back to v4.18.1 at 18:40 UTC"),
        (10, _ts(yesterday, 9, 15), _ts(yesterday, 18, 40),
         yesterday, "sev1", "checkout-adyen", "DE", "adyen",
         "Adyen 3DS2 card authorization timeouts in DE after checkout-service v4.18.2 deploy",
         "Same checkout-service v4.18.2 Adyen client timeout regression affecting DE 3DS2 cards; resolved on rollback at 18:40 UTC"),
    ]

    # 5. Daily traffic, Orders, Order Items, Payments, Refunds, Support Tickets
    orders: list[tuple] = []
    order_items: list[tuple] = []
    payments: list[tuple] = []
    refunds: list[tuple] = []
    daily_traffic: list[tuple] = []
    support_tickets: list[tuple] = []

    order_id = 500001
    item_id = 800001
    payment_id = 700001
    refund_id = 300001
    ticket_id = 900001

    # Provider distribution by country
    country_providers = {
        "NL": (("adyen", 0.64), ("stripe", 0.16), ("paypal", 0.12), ("klarna", 0.08)),
        "DE": (("adyen", 0.56), ("paypal", 0.20), ("klarna", 0.14), ("stripe", 0.10)),
        "BE": (("adyen", 0.42), ("stripe", 0.30), ("paypal", 0.18), ("klarna", 0.10)),
        "FR": (("stripe", 0.54), ("paypal", 0.24), ("adyen", 0.14), ("klarna", 0.08)),
        "UK": (("stripe", 0.62), ("paypal", 0.22), ("klarna", 0.10), ("adyen", 0.06)),
    }

    for day_idx in range(days):
        cur_day = start_date + timedelta(days=day_idx)
        dow = cur_day.weekday()  # 0=Mon .. 6=Sun
        is_today = cur_day == ref
        is_yesterday = cur_day == yesterday
        is_ios_incident = ios_start <= cur_day <= ios_end
        is_post_stockout = cur_day >= yesterday

        # Realistic seasonality: gentle Q4 ramp + Thu/Fri/Sun lift + slight Mon/Tue dip
        dow_mult = (0.93, 0.95, 1.00, 1.05, 1.12, 1.04, 1.08)[dow]
        q4_ramp = 1.0 + 0.16 * (day_idx / max(1, days - 1))
        if cur_day >= ref - timedelta(days=14):
            q4_ramp += 0.06  # Pre-Black Friday demand lift
        day_noise = rng.uniform(0.95, 1.05)

        # Partial day for today (up to ~10:30 UTC so yesterday is the latest full day)
        day_fraction = 0.42 if is_today else 1.0
        base_daily_orders = int(round(196 * dow_mult * q4_ramp * day_noise * day_fraction))

        # Track completed orders per (country, channel, device) for daily_traffic alignment
        completed_counts: dict[tuple[str, str], int] = {}
        attempted_counts: dict[tuple[str, str], int] = {}

        for _ in range(base_daily_orders):
            country = _pick_weighted(rng, COUNTRIES, [COUNTRY_WEIGHTS[c] for c in COUNTRIES])
            # Channel mix (with Q4 Paid Social push in FR/UK)
            if cur_day >= ref - timedelta(days=35) and country in ("FR", "UK"):
                ch_weights = (0.16, 0.20, 0.18, 0.28, 0.11, 0.07)
            else:
                ch_weights = (0.21, 0.25, 0.22, 0.14, 0.12, 0.06)
            channel = _pick_weighted(rng, CHANNELS, ch_weights)

            device = _pick_weighted(rng, DEVICES, (0.44, 0.31, 0.15, 0.10))
            if is_ios_incident and device == "ios_app" and rng.random() < 0.62:
                # Crashed before order creation; reflected as dropped checkout_starts -> orders in daily_traffic
                continue

            # Pick customer from country
            cust_id, cust_seg, cust_tier = rng.choice(cust_by_country[country])

            # Order timestamp
            max_hour = 10 if is_today else 23
            # Realistic daytime shopping distribution (peaking 10:00 - 20:00 UTC)
            if is_today:
                hour = rng.randint(0, max_hour)
            else:
                hour = _pick_weighted(
                    rng,
                    list(range(24)),
                    [1, 1, 1, 1, 1, 2, 3, 5, 7, 9, 10, 11, 11, 11, 11, 11, 11, 10, 9, 8, 7, 5, 3, 2],
                )
            minute = rng.randint(0, 59)
            created_at = datetime.combine(cur_day, time(hour, minute, rng.randint(0, 59)), tzinfo=timezone.utc)

            # Pick 1 to 3 distinct items
            n_items = _pick_weighted(rng, (1, 2, 3), (0.64, 0.27, 0.09))
            weights = prod_weights_no_101 if is_post_stockout else prod_weights_normal
            # Secondary effect on yesterday: ~15% of flagship AeroPulse Pro shoppers abandon cart instead of substituting
            if is_post_stockout and rng.random() < 0.15:
                continue

            chosen_pids: list[int] = []
            for _i in range(n_items):
                pid = _pick_weighted(rng, prod_ids, weights)
                if pid not in chosen_pids:
                    chosen_pids.append(pid)

            subtotal = Decimal("0.00")
            total_cost = Decimal("0.00")
            this_items = []
            for pid in chosen_pids:
                pinfo = prod_map[pid]
                qty = 1 if pinfo["price"] >= Decimal("100.00") else _pick_weighted(rng, (1, 2, 3), (0.76, 0.19, 0.05))
                if cust_seg == "enterprise" and rng.random() < 0.35:
                    qty += rng.randint(1, 3)
                line_rev = pinfo["price"] * qty
                line_cost = pinfo["cost"] * qty
                subtotal += line_rev
                total_cost += line_cost
                this_items.append((item_id, order_id, cur_day, pid, pinfo["category"], qty, pinfo["price"], pinfo["cost"], line_rev))
                item_id += 1

            # Promo & discount logic
            promo_code = None
            discount_rate = Decimal("0.00")
            if channel == "paid_social" and cur_day >= ref - timedelta(days=35) and country in ("FR", "UK"):
                if rng.random() < 0.72:
                    promo_code = "PROMO20"
                    discount_rate = Decimal("0.20")
            elif channel == "paid_social" and rng.random() < 0.45:
                promo_code = "SAVE15"
                discount_rate = Decimal("0.15")
            elif channel == "email" and cur_day >= ref - timedelta(days=14) and cust_tier in ("vip", "returning"):
                if rng.random() < 0.55:
                    promo_code = "VIP10"
                    discount_rate = Decimal("0.10")
            elif channel == "paid_search" and rng.random() < 0.14:
                promo_code = "AUDIO10"
                discount_rate = Decimal("0.10")

            discount = (subtotal * discount_rate).quantize(Decimal("0.01"))
            shipping = Decimal("0.00") if subtotal >= Decimal("100.00") else Decimal("6.95")

            # Payment provider & method
            prov_pairs = country_providers[country]
            provider = _pick_weighted(rng, [x[0] for x in prov_pairs], [x[1] for x in prov_pairs])
            if provider == "adyen":
                method = "ideal" if (country == "NL" and rng.random() < 0.78) else ("sepa" if rng.random() < 0.18 else "card")
            elif provider == "stripe":
                method = "apple_pay" if (device == "ios_app" and rng.random() < 0.55) else "card"
            elif provider == "paypal":
                method = "paypal"
            else:
                method = "klarna_pay_later"

            # Payment outcome (baseline ~2.6% fail, PLUS yesterday's Sev1 Adyen NL/DE incident!)
            in_adyen_window = (
                is_yesterday
                and provider == "adyen"
                and country in ("NL", "DE")
                and (9 < hour < 18 or (hour == 9 and minute >= 15) or (hour == 18 and minute <= 40))
            )
            in_klarna_window = (cur_day == ref - timedelta(days=25) and provider == "klarna" and country == "DE" and hour in (10, 11))

            if in_adyen_window:
                fail_prob = 0.90
            elif is_yesterday and provider == "adyen" and country in ("NL", "DE") and hour in (8, 19):
                # Slight ramp / tail around deploy & rollback
                fail_prob = 0.20
            elif in_klarna_window:
                fail_prob = 0.72
            else:
                fail_prob = 0.026

            payment_failed = rng.random() < fail_prob
            if payment_failed:
                if in_adyen_window:
                    if method == "ideal":
                        p_status = "error_5xx"
                        fail_code = "IDEAL_ISSUER_GATEWAY_504"
                    else:
                        p_status = "timeout"
                        fail_code = "ADYEN_3DS_TIMEOUT"
                    latency_ms = rng.randint(6800, 12400)
                elif in_klarna_window:
                    p_status = "error_5xx"
                    fail_code = "KLARNA_WIDGET_CSP_BLOCK"
                    latency_ms = rng.randint(1500, 3200)
                else:
                    p_status = "declined"
                    fail_code = rng.choice(["INSUFFICIENT_FUNDS", "DO_NOT_HONOR", "EXPIRED_CARD", "3DS_ABANDONED"])
                    latency_ms = rng.randint(240, 720)
                order_status = "payment_failed"
                net_rev = Decimal("0.00")
                gross_margin = Decimal("0.00")
            else:
                p_status = "captured"
                fail_code = None
                latency_ms = rng.randint(210, 560)
                if rng.random() < 0.015:
                    order_status = "cancelled"
                    net_rev = Decimal("0.00")
                    gross_margin = Decimal("0.00")
                else:
                    order_status = "completed"
                    net_rev = (subtotal - discount).quantize(Decimal("0.01"))
                    gross_margin = (net_rev - total_cost).quantize(Decimal("0.01"))

            attempted_amount = (subtotal - discount + shipping).quantize(Decimal("0.01"))
            payments.append((
                payment_id, order_id, created_at, cur_day, country, provider, method,
                attempted_amount, p_status, fail_code, latency_ms,
            ))
            payment_id += 1

            # Refund logic (only on completed orders, with Smart Thermostat v3 firmware spike last 7 days!)
            refunded_this_order = False
            if order_status == "completed":
                for it in this_items:
                    _, _, _, pid, cat, qty, uprice, _, lrev = it
                    is_thermostat_spike = (pid == 204 and cur_day >= ref - timedelta(days=12))
                    base_refund_p = 0.042
                    if is_thermostat_spike:
                        refund_p = 0.36
                    elif channel == "paid_social":
                        refund_p = 0.068
                    else:
                        refund_p = base_refund_p

                    if rng.random() < refund_p:
                        if is_thermostat_spike:
                            # Refunds land in the last 6 days (after firmware v2.4.0 rollout)
                            ref_day = max(thermostat_fw_day, cur_day + timedelta(days=rng.randint(1, 5)))
                            if ref_day > yesterday:
                                ref_day = yesterday
                            reason = "firmware_issue" if rng.random() < 0.84 else "defective_hardware"
                        else:
                            ref_day = cur_day + timedelta(days=rng.randint(2, 11))
                            if ref_day > yesterday:
                                continue
                            reason = _pick_weighted(
                                rng,
                                ("changed_mind", "wrong_size_or_fit", "late_delivery", "defective_hardware", "damaged_in_transit"),
                                (0.38, 0.22, 0.16, 0.14, 0.10),
                            )
                        ref_ts = datetime.combine(ref_day, time(rng.randint(8, 20), rng.randint(0, 59)), tzinfo=timezone.utc)
                        refunds.append((refund_id, order_id, pid, ref_day, ref_ts, country, cat, lrev, reason))
                        refund_id += 1
                        refunded_this_order = True

                        # Matching support ticket for defect / firmware refunds
                        if reason in ("firmware_issue", "defective_hardware") and rng.random() < 0.65:
                            support_tickets.append((
                                ticket_id, ref_ts - timedelta(hours=rng.randint(1, 18)), ref_day,
                                cust_id, order_id, country, "product_defect",
                                "high" if reason == "firmware_issue" else "medium",
                                "open" if ref_day >= ref - timedelta(days=2) else "resolved",
                                rng.randint(18, 95),
                            ))
                            ticket_id += 1

            # Support ticket for payment failures (surge on yesterday!)
            if payment_failed and (in_adyen_window and rng.random() < 0.42 or (not in_adyen_window and rng.random() < 0.08)):
                support_tickets.append((
                    ticket_id, created_at + timedelta(minutes=rng.randint(4, 38)), cur_day,
                    cust_id, order_id, country, "payment_failure",
                    "urgent" if in_adyen_window else "medium",
                    "open" if is_yesterday else "resolved",
                    rng.randint(12, 65) if in_adyen_window else rng.randint(25, 110),
                ))
                ticket_id += 1

            # Background routine support tickets (~3% of completed orders)
            if order_status == "completed" and not refunded_this_order and rng.random() < 0.025:
                topic = rng.choice(["shipping_delay", "refund_status", "account_access", "promo_code"])
                t_day = min(yesterday, cur_day + timedelta(days=rng.randint(0, 3)))
                t_ts = datetime.combine(t_day, time(rng.randint(8, 21), rng.randint(0, 59)), tzinfo=timezone.utc)
                support_tickets.append((
                    ticket_id, t_ts, t_day, cust_id, order_id, country, topic, "low",
                    "open" if t_day >= ref - timedelta(days=1) else "resolved",
                    rng.randint(20, 140),
                ))
                ticket_id += 1

            orders.append((
                order_id, cur_day, created_at, cust_id, country, channel, device,
                order_status, provider, promo_code, subtotal, discount, shipping,
                net_rev, gross_margin,
            ))
            order_items.extend(this_items)

            key = (country, channel if channel in TRAFFIC_CHANNELS else "direct")
            attempted_counts[key] = attempted_counts.get(key, 0) + 1
            if order_status == "completed":
                completed_counts[key] = completed_counts.get(key, 0) + 1

            order_id += 1

        # Build aligned daily_traffic rows (one per country x traffic_channel)
        for country in COUNTRIES:
            for ch in TRAFFIC_CHANNELS:
                completed = completed_counts.get((country, ch), 0)
                attempted = attempted_counts.get((country, ch), 0)

                # Healthy sessions & checkout starts EVEN on yesterday (proving it's a checkout failure, not traffic drop)
                base_cvr = {
                    "direct": 0.044,
                    "organic_search": 0.036,
                    "paid_search": 0.038,
                    "paid_social": 0.015 if (cur_day >= ref - timedelta(days=35) and country in ("FR", "UK")) else 0.022,
                    "email": 0.062,
                }[ch]
                # Use attempted (not completed) so sessions stay normal during yesterday's Adyen outage!
                effective_orders_for_traffic = max(1, attempted)
                if is_yesterday and country in ("NL", "DE"):
                    # Keep traffic slightly elevated for pre-Black Friday browsing
                    effective_orders_for_traffic = int(round(effective_orders_for_traffic * 1.06))
                sessions = int(round((effective_orders_for_traffic / base_cvr) * rng.uniform(0.92, 1.08)))
                product_views = int(round(sessions * rng.uniform(1.8, 2.5)))
                add_to_carts = int(round(sessions * base_cvr * rng.uniform(2.5, 3.3)))
                checkout_starts = max(attempted, int(round(attempted * rng.uniform(1.22, 1.40))))
                if is_ios_incident:
                    # Extra abandoned checkouts during iOS crash window
                    checkout_starts = int(round(checkout_starts * 1.18))

                # Ad spend aligned with active campaigns
                if ch == "paid_social":
                    if cur_day >= ref - timedelta(days=35) and country in ("FR", "UK"):
                        ad_spend = rng.uniform(1550, 1920) * day_fraction
                    elif country == "DE":
                        ad_spend = rng.uniform(950, 1280) * day_fraction
                    else:
                        ad_spend = rng.uniform(320, 480) * day_fraction
                elif ch == "paid_search":
                    ad_spend = (COUNTRY_WEIGHTS[country] * 2400) * rng.uniform(0.9, 1.12) * day_fraction
                elif ch == "email":
                    ad_spend = (COUNTRY_WEIGHTS[country] * 260) * rng.uniform(0.85, 1.15) * day_fraction
                else:
                    ad_spend = 0.0

                device_dominant = "mobile_web" if ch == "paid_social" else ("ios_app" if (ch == "email" and rng.random() < 0.35) else "desktop")
                daily_traffic.append((
                    cur_day, country, ch, device_dominant,
                    sessions, product_views, add_to_carts, checkout_starts, completed,
                    _money(ad_spend),
                ))

    return WarehouseDataset(
        reference_date=ref,
        customers=customers,
        products=products,
        orders=orders,
        order_items=order_items,
        payments=payments,
        refunds=refunds,
        daily_traffic=daily_traffic,
        marketing_campaigns=marketing_campaigns,
        checkout_incidents=checkout_incidents,
        support_tickets=support_tickets,
    )


DDL_STATEMENTS = [
    f"CREATE SCHEMA IF NOT EXISTS {COMMERCE_SCHEMA}",
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.customers (
        customer_id bigint PRIMARY KEY,
        created_at timestamptz NOT NULL,
        country text NOT NULL,
        segment text NOT NULL,
        acquisition_channel text NOT NULL,
        lifecycle_tier text NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.products (
        product_id integer PRIMARY KEY,
        sku text NOT NULL UNIQUE,
        product_name text NOT NULL,
        category text NOT NULL,
        brand text NOT NULL,
        unit_price_eur numeric(10, 2) NOT NULL,
        unit_cost_eur numeric(10, 2) NOT NULL,
        in_stock boolean NOT NULL,
        stock_level integer NOT NULL,
        launched_at date NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.orders (
        order_id bigint PRIMARY KEY,
        order_date date NOT NULL,
        created_at timestamptz NOT NULL,
        customer_id bigint NOT NULL REFERENCES {COMMERCE_SCHEMA}.customers(customer_id),
        country text NOT NULL,
        channel text NOT NULL,
        device_type text NOT NULL,
        status text NOT NULL,
        payment_provider text NOT NULL,
        promo_code text,
        subtotal_eur numeric(12, 2) NOT NULL,
        discount_eur numeric(12, 2) NOT NULL,
        shipping_eur numeric(12, 2) NOT NULL,
        net_revenue_eur numeric(12, 2) NOT NULL,
        gross_margin_eur numeric(12, 2) NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.order_items (
        order_item_id bigint PRIMARY KEY,
        order_id bigint NOT NULL REFERENCES {COMMERCE_SCHEMA}.orders(order_id),
        order_date date NOT NULL,
        product_id integer NOT NULL REFERENCES {COMMERCE_SCHEMA}.products(product_id),
        category text NOT NULL,
        quantity integer NOT NULL,
        unit_price_eur numeric(10, 2) NOT NULL,
        unit_cost_eur numeric(10, 2) NOT NULL,
        line_revenue_eur numeric(12, 2) NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.payments (
        payment_id bigint PRIMARY KEY,
        order_id bigint NOT NULL REFERENCES {COMMERCE_SCHEMA}.orders(order_id),
        attempted_at timestamptz NOT NULL,
        payment_date date NOT NULL,
        country text NOT NULL,
        payment_provider text NOT NULL,
        payment_method text NOT NULL,
        amount_eur numeric(12, 2) NOT NULL,
        status text NOT NULL,
        failure_code text,
        latency_ms integer NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.refunds (
        refund_id bigint PRIMARY KEY,
        order_id bigint NOT NULL REFERENCES {COMMERCE_SCHEMA}.orders(order_id),
        product_id integer NOT NULL REFERENCES {COMMERCE_SCHEMA}.products(product_id),
        refund_date date NOT NULL,
        created_at timestamptz NOT NULL,
        country text NOT NULL,
        category text NOT NULL,
        refund_amount_eur numeric(12, 2) NOT NULL,
        reason text NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.daily_traffic (
        traffic_date date NOT NULL,
        country text NOT NULL,
        channel text NOT NULL,
        device_type text NOT NULL,
        sessions integer NOT NULL,
        product_views integer NOT NULL,
        add_to_carts integer NOT NULL,
        checkout_starts integer NOT NULL,
        orders_completed integer NOT NULL,
        ad_spend_eur numeric(12, 2) NOT NULL,
        PRIMARY KEY (traffic_date, country, channel)
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.marketing_campaigns (
        campaign_id integer PRIMARY KEY,
        campaign_name text NOT NULL,
        channel text NOT NULL,
        target_country text NOT NULL,
        promo_code text,
        start_date date NOT NULL,
        end_date date NOT NULL,
        daily_budget_eur numeric(10, 2) NOT NULL,
        status text NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.checkout_incidents (
        incident_id integer PRIMARY KEY,
        started_at timestamptz NOT NULL,
        resolved_at timestamptz,
        incident_date date NOT NULL,
        severity text NOT NULL,
        component text NOT NULL,
        affected_country text NOT NULL,
        affected_provider text,
        summary text NOT NULL,
        root_cause text NOT NULL
    )
    """,
    f"""
    CREATE TABLE {COMMERCE_SCHEMA}.support_tickets (
        ticket_id bigint PRIMARY KEY,
        created_at timestamptz NOT NULL,
        ticket_date date NOT NULL,
        customer_id bigint NOT NULL REFERENCES {COMMERCE_SCHEMA}.customers(customer_id),
        order_id bigint REFERENCES {COMMERCE_SCHEMA}.orders(order_id),
        country text NOT NULL,
        topic text NOT NULL,
        priority text NOT NULL,
        status text NOT NULL,
        first_response_minutes integer NOT NULL
    )
    """,
    f"CREATE INDEX idx_orders_date_country_status ON {COMMERCE_SCHEMA}.orders (order_date, country, status)",
    f"CREATE INDEX idx_orders_provider_date ON {COMMERCE_SCHEMA}.orders (payment_provider, order_date)",
    f"CREATE INDEX idx_order_items_date_product ON {COMMERCE_SCHEMA}.order_items (order_date, product_id)",
    f"CREATE INDEX idx_payments_date_provider_status ON {COMMERCE_SCHEMA}.payments (payment_date, payment_provider, status)",
    f"CREATE INDEX idx_refunds_date_product ON {COMMERCE_SCHEMA}.refunds (refund_date, product_id)",
    f"CREATE INDEX idx_tickets_date_topic ON {COMMERCE_SCHEMA}.support_tickets (ticket_date, topic)",
]


def seed_postgres_warehouse(
    *,
    reference_date: date | None = None,
    refresh: bool = False,
    host: str = "127.0.0.1",
    port: int = COMMERCE_PORT,
) -> dict[str, int]:
    """Create & populate `commerce_warehouse` in the local Postgres warehouse instance."""
    import psycopg
    from psycopg import sql

    admin_pw = os.environ.get("WAREHOUSE_ADMIN_PASSWORD", "live-review-warehouse-admin")
    admin_conn = None
    for _ in range(40):
        try:
            admin_conn = psycopg.connect(
                host=host, port=port, dbname="postgres",
                user="warehouse_admin", password=admin_pw,
                connect_timeout=2, autocommit=True,
            )
            break
        except Exception:
            time_mod.sleep(0.5)
    if admin_conn is None:
        raise RuntimeError(f"Warehouse Postgres at {host}:{port} did not become ready.")

    try:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (COMMERCE_RO_USER,))
            if cur.fetchone() is None:
                cur.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(COMMERCE_RO_USER),
                        sql.Literal(COMMERCE_RO_PASSWORD),
                    )
                )
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (COMMERCE_DB,))
            if cur.fetchone() is None:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(COMMERCE_DB)))
    finally:
        admin_conn.close()

    ds = generate_dataset(reference_date=reference_date)

    with psycopg.connect(
        host=host, port=port, dbname=COMMERCE_DB,
        user="warehouse_admin", password=admin_pw, connect_timeout=5,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT to_regclass(%s)",
                (f"{COMMERCE_SCHEMA}.orders",),
            )
            exists = cur.fetchone()[0] is not None
            if exists and not refresh:
                counts = {}
                for rel in COMMERCE_RELATIONS:
                    cur.execute(f"SELECT count(*) FROM {rel}")
                    counts[rel] = cur.fetchone()[0]
                return counts

            cur.execute(f"DROP SCHEMA IF EXISTS {COMMERCE_SCHEMA} CASCADE")
            for stmt in DDL_STATEMENTS:
                cur.execute(stmt)

            loads = [
                ("customers", "(customer_id, created_at, country, segment, acquisition_channel, lifecycle_tier)", ds.customers),
                ("products", "(product_id, sku, product_name, category, brand, unit_price_eur, unit_cost_eur, in_stock, stock_level, launched_at)", ds.products),
                ("orders", "(order_id, order_date, created_at, customer_id, country, channel, device_type, status, payment_provider, promo_code, subtotal_eur, discount_eur, shipping_eur, net_revenue_eur, gross_margin_eur)", ds.orders),
                ("order_items", "(order_item_id, order_id, order_date, product_id, category, quantity, unit_price_eur, unit_cost_eur, line_revenue_eur)", ds.order_items),
                ("payments", "(payment_id, order_id, attempted_at, payment_date, country, payment_provider, payment_method, amount_eur, status, failure_code, latency_ms)", ds.payments),
                ("refunds", "(refund_id, order_id, product_id, refund_date, created_at, country, category, refund_amount_eur, reason)", ds.refunds),
                ("daily_traffic", "(traffic_date, country, channel, device_type, sessions, product_views, add_to_carts, checkout_starts, orders_completed, ad_spend_eur)", ds.daily_traffic),
                ("marketing_campaigns", "(campaign_id, campaign_name, channel, target_country, promo_code, start_date, end_date, daily_budget_eur, status)", ds.marketing_campaigns),
                ("checkout_incidents", "(incident_id, started_at, resolved_at, incident_date, severity, component, affected_country, affected_provider, summary, root_cause)", ds.checkout_incidents),
                ("support_tickets", "(ticket_id, created_at, ticket_date, customer_id, order_id, country, topic, priority, status, first_response_minutes)", ds.support_tickets),
            ]
            counts = {}
            for table, cols, rows in loads:
                with cur.copy(f"COPY {COMMERCE_SCHEMA}.{table} {cols} FROM STDIN") as copy:
                    for row in rows:
                        copy.write_row(row)
                counts[f"{COMMERCE_SCHEMA}.{table}"] = len(rows)

            cur.execute(f"REVOKE ALL ON SCHEMA public FROM {COMMERCE_RO_USER}")
            cur.execute(f"GRANT USAGE ON SCHEMA {COMMERCE_SCHEMA} TO {COMMERCE_RO_USER}")
            cur.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {COMMERCE_SCHEMA} TO {COMMERCE_RO_USER}")
            cur.execute(f"REVOKE CREATE ON SCHEMA {COMMERCE_SCHEMA} FROM {COMMERCE_RO_USER}")
            cur.execute("ANALYZE")
        conn.commit()
    return counts


def register_commerce_source(org, studio, users):
    """Register `commerce_warehouse` DataSource + enabled SourceReadGrant idempotently."""
    from apps.datasources.models import DataSource
    from apps.assistant.source_models import SourceReadGrant
    from apps.orgs.models import OrgMembership

    for user in users:
        OrgMembership.objects.get_or_create(
            org=org, user=user, defaults={"role": "member"},
        )

    ds, _ = DataSource.objects.update_or_create(
        studio=studio,
        name=COMMERCE_SOURCE_NAME,
        defaults={
            "type": "postgres",
            "description": (
                "European e-commerce analytics warehouse (orders, items, payments, "
                "refunds, daily traffic, marketing campaigns, checkout incidents, "
                "products, customers, support tickets)."
            ),
            "config": {"host": "127.0.0.1", "port": COMMERCE_PORT, "database": COMMERCE_DB},
            "credentials": {"user": COMMERCE_RO_USER, "password": COMMERCE_RO_PASSWORD},
        },
    )
    grant, created = SourceReadGrant.objects.get_or_create(
        studio=studio,
        datasource=ds,
        defaults={"enabled": True, "relations": list(COMMERCE_RELATIONS)},
    )
    if not created and (not grant.enabled or grant.relations != list(COMMERCE_RELATIONS)):
        grant.enabled = True
        grant.relations = list(COMMERCE_RELATIONS)
        grant.revision += 1
        grant.save()
    grant.users.add(*users)
    return ds, grant
