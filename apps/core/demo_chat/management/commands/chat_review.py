"""Seed or service only the explicitly marked disposable review database."""
import signal
import threading
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, connections, transaction
from django.db.models import Q
from django.conf import settings
from django.utils import timezone

from apps.core.demo_chat.scenario import MARKER, HELP, profile_guard, guard


class Command(BaseCommand):
    help = 'Disposable synthetic Chat review seed/worker; requires chat_review settings.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['seed', 'worker'])

    def handle(self, action, **options):
        profile_guard()
        if action == 'seed':
            self.seed()
        else:
            self.worker()

    def seed(self):
        from apps.orgs.models import Organization, OrgAssistantConfig, OrgMembership
        from apps.studios.models import Studio, StudioRepo
        from apps.accounts.dev import _persona_user
        from apps.assistant.models import AssistantSession
        from apps.core.demo_chat.data import sales
        # Never adopt an existing unmarked installation, even with matching env.
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('chat_review314_marker')")
            marked = cursor.fetchone()[0] is not None
        if not marked and (Organization.objects.exists() or (settings.DATA_DIR / '.chat-review314').exists()):
            raise CommandError('Refusing to mark an existing non-review data store.')
        if marked:
            guard()
            self.stdout.write('Reusing marked review data; conversations and reports preserved.')
            return
        with transaction.atomic():
            org = Organization.objects.create(slug='demo', name='SIMULATION · fabricated sales')
            studio = Studio.objects.create(org=org, slug='demo', name='Synthetic Chat review')
            studio.ensure_dirs()
            StudioRepo.objects.create(studio=studio, repo_url='https://github.com/trellum-chat314-synthetic/never-publish.git',
                branch='main', auth_method='https_token', token=MARKER,
                last_synced_sha='a' * 40, verified_sha='a' * 40,
                initialization_state='manifest', verified_generation=1)
            OrgAssistantConfig.objects.create(org=org, enabled=True, provider='openai', api_key=MARKER,
                model='SIMULATION-fixed-sales-314', actions_enabled=True)
            admin = _persona_user('superuser')
            OrgMembership.objects.create(org=org, user=admin, role='admin')
            developer = _persona_user('developer:demo/demo')
            _persona_user('viewer:demo/demo')
            for user in (admin, developer):
                AssistantSession.objects.create(org=org, studio=studio, user=user, purpose='workspace',
                    title='Synthetic review · start here',
                    authoring_context={'version': 1, 'pins': [], 'blocked': ''},
                    state={'transcript': [dict(role='assistant', content=HELP)]})
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE chat_review314_marker (marker text PRIMARY KEY)')
                cursor.execute('INSERT INTO chat_review314_marker VALUES (%s)', [MARKER])
        (settings.DATA_DIR / '.chat-review314').write_text(MARKER)
        sales().to_csv(settings.DATA_DIR / 'synthetic-orders.csv', index=False)
        self.stdout.write('Seeded fabricated warehouse, sample identities and welcome chats. No external effects.')

    def worker(self):
        guard()
        stopped = threading.Event()
        signal.signal(signal.SIGTERM, lambda *args: stopped.set())
        signal.signal(signal.SIGINT, lambda *args: stopped.set())
        self.stdout.write('Synthetic review worker: native preparation/review/local publication/activation and read-only retention estimates. No cleanup.')
        while not stopped.is_set():
            try:
                guard()
                self.publication_tick()
                self.prepare_retention_estimate()
            except Exception as exc:
                # No private payload, source or secrets in worker logs.
                self.stderr.write('Synthetic review tick failed: ' + type(exc).__name__)
            finally:
                connections.close_all()
            stopped.wait(0.5)

    def publication_tick(self):
        """Run the real durable combined flow with this profile's external seams."""
        from apps.assistant import document_captures, document_preview, private_preview, review_preparation, publication_operations, native_activation
        guard()
        private_preview.run_once()
        document_captures.run_once()
        document_preview.run_once()
        review_preparation.process_next()
        publication_operations.process_next()
        native_activation.process_next()

    def prepare_retention_estimate(self):
        """One bounded estimate page; never dispatch policy activation or cleanup."""
        from apps.assistant.retention import _limits
        from apps.orgs.models import GeneratedRetentionImpact
        from apps.orgs.generated_retention_impact import tick
        guard()
        with transaction.atomic():
            _limits()
            identity = GeneratedRetentionImpact.objects.filter(org__slug='demo', state__in=['accepted', 'running']).filter(
                Q(lease_until__isnull=True) | Q(lease_until__lte=timezone.now())).order_by('created_at', 'pk').values_list('pk', flat=True).first()
        if identity is not None:
            tick(identity)
