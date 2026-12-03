"""Seed or service the explicitly dedicated disposable live-AI review."""
import json
import os
import signal
import threading
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, connections, transaction
from django.utils import timezone

from apps.core.live_chat_review.profile import MARKER, guard, profile_guard

WAREHOUSE_DB = 'synthetic_warehouse'
WAREHOUSE_PORT = 5544
WAREHOUSE_RO_USER = 'analyst_ro'
WAREHOUSE_RO_PASSWORD = 'synthetic-ro-password-315'


def _seed_warehouse_table():
    """Populate the disposable loopback Postgres warehouse with fabricated orders."""
    import psycopg
    from psycopg import sql
    from apps.core.demo_chat.data import sales

    admin_pw = os.environ.get('WAREHOUSE_ADMIN_PASSWORD', 'live-review-warehouse-admin')
    conn = None
    for _ in range(60):
        try:
            conn = psycopg.connect(
                host='127.0.0.1', port=WAREHOUSE_PORT, dbname=WAREHOUSE_DB,
                user='warehouse_admin', password=admin_pw, connect_timeout=2,
            )
            break
        except Exception:
            time.sleep(0.5)
    if conn is None:
        raise RuntimeError('Disposable synthetic warehouse on 127.0.0.1:5544 did not become ready.')

    with conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (WAREHOUSE_RO_USER,))
            if cur.fetchone() is None:
                cur.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(WAREHOUSE_RO_USER),
                        sql.Literal(WAREHOUSE_RO_PASSWORD),
                    )
                )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS public.sales (
                    day date NOT NULL,
                    region text NOT NULL,
                    channel text NOT NULL,
                    orders integer NOT NULL,
                    units integer NOT NULL,
                    revenue integer NOT NULL,
                    cost integer NOT NULL,
                    late integer NOT NULL
                )
            """)
            cur.execute("SELECT count(*) FROM public.sales")
            if cur.fetchone()[0] == 0:
                frame = sales()
                rows = [
                    (r.day, str(r.region), str(r.channel), int(r.orders),
                     int(r.units), int(r.revenue), int(r.cost), int(r.late))
                    for r in frame.itertuples(index=False)
                ]
                with cur.copy(
                    "COPY public.sales (day, region, channel, orders, units, revenue, cost, late) FROM STDIN"
                ) as copy:
                    for row in rows:
                        copy.write_row(row)
            cur.execute(f"GRANT USAGE ON SCHEMA public TO {WAREHOUSE_RO_USER}")
            cur.execute(f"GRANT SELECT ON TABLE public.sales TO {WAREHOUSE_RO_USER}")
            cur.execute(f"REVOKE CREATE ON SCHEMA public FROM {WAREHOUSE_RO_USER}")
    conn.close()


def _ensure_warehouse_source_and_grant(org, studio, users):
    """Register the disposable Postgres source + SourceReadGrant idempotently."""
    from apps.datasources.models import DataSource
    from apps.assistant.source_models import SourceReadGrant
    from apps.orgs.models import OrgMembership

    for user in users:
        OrgMembership.objects.get_or_create(
            org=org, user=user, defaults={'role': 'member'},
        )
    ds, _ = DataSource.objects.get_or_create(
        studio=studio,
        name='synthetic_warehouse',
        defaults={
            'type': 'postgres',
            'config': {'host': '127.0.0.1', 'port': WAREHOUSE_PORT, 'database': WAREHOUSE_DB},
            'credentials': {'user': WAREHOUSE_RO_USER, 'password': WAREHOUSE_RO_PASSWORD},
        },
    )
    grant, created = SourceReadGrant.objects.get_or_create(
        studio=studio,
        datasource=ds,
        defaults={'enabled': True, 'relations': ['public.sales']},
    )
    if not created and (not grant.enabled or grant.relations != ['public.sales']):
        grant.enabled = True
        grant.relations = ['public.sales']
        grant.revision += 1
        grant.save()
    grant.users.add(*users)


class Command(BaseCommand):
    help = 'Seed or run the worker for the disposable live-AI review.'

    def add_arguments(self, parser):
        parser.add_argument('action', nargs='?', default='seed', choices=['seed', 'worker'])

    def handle(self, action='seed', **options):
        profile_guard()
        if action == 'worker':
            self.worker()
        else:
            self.seed()

    def seed(self):
        from apps.orgs.models import Organization, OrgAssistantConfig, OrgMembership
        from apps.studios.models import Studio
        from apps.accounts.models import User
        from apps.accounts.dev import _persona_user
        from apps.reports.models import Report
        from apps.core.demo_chat.data import sales, context
        from trellum.preview import export_preview
        from trellum.preview.render import render_preview

        marker = settings.DATA_DIR / '.chat-live-review315'
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('chat_live_review315_marker')")
            marked = cursor.fetchone()[0] is not None
        if marked:
            guard()
            # Idempotently enable authoring actions + sample warehouse source while
            # preserving any API key, model choice, enabled flag and conversations.
            with transaction.atomic():
                org = Organization.objects.get(slug='demo')
                studio = Studio.objects.get(org=org, slug='demo')
                if org.name != 'SYNTHETIC DATA · live AI workspace':
                    org.name = 'SYNTHETIC DATA · live AI workspace'
                    org.save(update_fields=['name'])
                if studio.name != 'Synthetic sales · live AI':
                    studio.name = 'Synthetic sales · live AI'
                    studio.save(update_fields=['name'])
                cfg = OrgAssistantConfig.objects.filter(org=org).first()
                if cfg is not None and not cfg.actions_enabled:
                    cfg.actions_enabled = True
                    cfg.save(update_fields=['actions_enabled'])
                admin = _persona_user('superuser')
                developer = _persona_user('developer:demo/demo')
                _ensure_warehouse_source_and_grant(org, studio, [admin, developer])
            self.stdout.write('Reusing marked live review; preserved API key, settings and conversations; ensured authoring and warehouse grant.')
            return
        if Organization.objects.exists() or User.objects.exists() or marker.exists() or any(settings.DATA_DIR.iterdir()):
            raise CommandError('Refusing an existing, unmarked installation or data volume.')
        with transaction.atomic():
            org = Organization.objects.create(slug='demo', name='SYNTHETIC DATA · live AI workspace')
            studio = Studio.objects.create(org=org, slug='demo', name='Synthetic sales · live AI')
            studio.ensure_dirs()
            OrgAssistantConfig.objects.create(org=org, enabled=False, provider='openai', openai_api='responses',
                model='gpt-4o', api_key='', actions_enabled=True, share_report_source=False,
                monthly_budget_usd='2.00', per_user_budget_usd='1.00')
            admin = _persona_user('superuser')
            OrgMembership.objects.create(org=org, user=admin, role='admin')
            developer = _persona_user('developer:demo/demo')
            _persona_user('viewer:demo/demo')
            _ensure_warehouse_source_and_grant(org, studio, [admin, developer])
            slug = 'synthetic-sales'
            title = 'Synthetic sales · fixed review artifact'
            Report.objects.create(studio=studio, slug=slug, name=title,
                description='Fabricated orders, EUR; exploratory observations only. No real tenant data.',
                config={'name': title, 'description': 'Fixed fabricated orders; no external database.'})
            output = studio.output_dir / slug
            output.mkdir(parents=True)
            frame = sales()
            frame['day'] = frame['day'].astype(str)
            columns = list(frame.columns)
            data = {'_ds_sales': {'_cols': columns, '_data': frame.values.tolist(), '_dict': {}}}
            (output / 'data.json').write_text(json.dumps(data), encoding='utf-8')
            (output / 'index.html').write_text(render_preview(export_preview(context(title))), encoding='utf-8')
            (output / '_meta.json').write_text(json.dumps({'schema_version': 1, 'slug': slug,
                'last_status': 'success', 'last_run': '2026-10-30T00:00:00Z',
                'details': {'datasets': [{'id': 'sales', 'rows': len(frame), 'columns': len(columns)}]}}), encoding='utf-8')
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE chat_live_review315_marker (marker text PRIMARY KEY)')
                cursor.execute('INSERT INTO chat_live_review315_marker VALUES (%s)', [MARKER])
        marker.write_text(MARKER)
        self.stdout.write('Seeded synthetic report, warehouse source grant and local personas. AI is disabled; no key or live call was used.')

    def worker(self):
        from apps.assistant import document_captures, document_preview, private_preview, private_runs, source_queries
        from apps.runner.models import WorkerHeartbeat

        guard()
        _seed_warehouse_table()
        stopped = threading.Event()
        signal.signal(signal.SIGTERM, lambda *args: stopped.set())
        signal.signal(signal.SIGINT, lambda *args: stopped.set())
        self.stdout.write('Live review worker started: Docker sandbox private runs, bwrap native previews, and loopback synthetic warehouse queries.')
        last_beat = 0.0
        while not stopped.is_set():
            worked = False
            try:
                guard()
                now = time.monotonic()
                if now - last_beat >= 10.0:
                    WorkerHeartbeat.objects.update_or_create(
                        worker_id='live-review-worker',
                        defaults={
                            'role': WorkerHeartbeat.ROLE_ALL,
                            'last_beat_at': timezone.now(),
                            'sandbox_mode': 'docker',
                        },
                    )
                    last_beat = now
                if source_queries.process_next(worker_id='live-review-worker', pools=[]):
                    worked = True
                if private_runs.process_next():
                    worked = True
                if private_preview.run_once():
                    worked = True
                if document_captures.run_once():
                    worked = True
                if document_preview.run_once():
                    worked = True
            except Exception as exc:
                self.stderr.write(f'Live review worker tick failed: {type(exc).__name__}: {exc}')
            finally:
                connections.close_all()
            if not worked:
                stopped.wait(0.5)
