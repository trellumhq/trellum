"""Seed and register the realistic European e-commerce analytics warehouse."""
from __future__ import annotations

from datetime import date

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.core.live_chat_review.profile import guard, profile_guard
from apps.core.live_chat_review.realistic_warehouse import (
    COMMERCE_DB,
    COMMERCE_SOURCE_NAME,
    register_commerce_source,
    seed_postgres_warehouse,
)


class Command(BaseCommand):
    help = "Seed the realistic commerce_warehouse PostgreSQL database and register its SourceReadGrant."

    def add_arguments(self, parser):
        parser.add_argument(
            "--refresh",
            action="store_true",
            help="Rebuild all analytics.* tables anchored to reference-date (default: today).",
        )
        parser.add_argument(
            "--reference-date",
            default=None,
            help="Anchor date YYYY-MM-DD (default: today, so yesterday is the latest full day).",
        )
        parser.add_argument("--db-only", action="store_true", help="Only populate Postgres warehouse tables.")
        parser.add_argument("--register-only", action="store_true", help="Only register DataSource and SourceReadGrant.")

    def handle(self, *args, **options):
        profile_guard()
        guard()

        ref = date.fromisoformat(options["reference_date"]) if options["reference_date"] else date.today()

        if not options["register_only"]:
            counts = seed_postgres_warehouse(reference_date=ref, refresh=options["refresh"])
            total = sum(counts.values())
            self.stdout.write(
                f"Seeded {COMMERCE_DB} anchored to {ref.isoformat()} ({len(counts)} tables, {total:,} rows):"
            )
            for rel, cnt in sorted(counts.items()):
                self.stdout.write(f"  {rel}: {cnt:,}")

        if not options["db_only"]:
            from apps.accounts.dev import _persona_user
            from apps.orgs.models import Organization
            from apps.studios.models import Studio

            with transaction.atomic():
                org = Organization.objects.get(slug="demo")
                studio = Studio.objects.get(org=org, slug="demo")
                admin = _persona_user("superuser")
                developer = _persona_user("developer:demo/demo")
                ds, grant = register_commerce_source(org, studio, [admin, developer])
            self.stdout.write(
                f"Registered DataSource '{COMMERCE_SOURCE_NAME}' (id={ds.pk}) and "
                f"SourceReadGrant (id={grant.pk}, {len(grant.relations)} relations) for demo/demo."
            )
