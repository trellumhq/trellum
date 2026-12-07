"""Read-only, bounded inventory of overlapping local and shared sources."""
import json

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Subquery

from apps.assistant.models import SourceReadGrant
from apps.core.models import AuditLog
from apps.datasources.models import DataSource
from apps.orgs.models import Organization


class Command(BaseCommand):
    help = "List local/shared source overlaps without reading credentials or changing access."

    def add_arguments(self, parser):
        parser.add_argument('--org', required=True)
        parser.add_argument('--after', type=int, default=0)
        parser.add_argument('--limit', type=int, default=25)

    def handle(self, *args, **options):
        limit, after = options['limit'], options['after']
        if not 1 <= limit <= 100 or not 0 <= after <= 9223372036854775807:
            raise CommandError('Use a limit from 1 to 100 and a valid nonnegative source ID cursor.')
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout = '5s'")
            org = Organization.objects.filter(slug=options['org']).values('id', 'slug').first()
            if org is None:
                raise CommandError('Organization not found.')
            shared = DataSource.objects.filter(org_id=org['id'], name=OuterRef('name'))
            overlaps = DataSource.objects.filter(studio__org_id=org['id'], pk__gt=after).annotate(
                shared_source_id=Subquery(shared.values('pk')[:1]),
            ).filter(shared_source_id__isnull=False).annotate(
                shadowed_ai_enabled=Exists(SourceReadGrant.objects.filter(
                    studio_id=OuterRef('studio_id'), datasource_id=OuterRef('shared_source_id'),
                    enabled=True,
                )),
            ).order_by('pk').values(
                'id', 'name', 'studio_id', 'studio__slug', 'shared_source_id', 'shadowed_ai_enabled',
            )
            rows = list(overlaps[:limit + 1])
            more = len(rows) > limit
            rows = rows[:limit]
            ids = {str(row[key]) for row in rows for key in ('id', 'shared_source_id')}
            events = list(AuditLog.objects.filter(
                org_id=org['id'], target_type='datasources.datasource', target_id__in=ids,
            ).order_by('-created_at', '-pk').values(
                'id', 'action', 'outcome', 'target_id', 'created_at',
            )[:101])
            report = {
                'organization': org['slug'], 'read_only': True,
                'credential_origin': 'Not recorded; a matching name does not prove a copied secret.',
                'rotation_notice': 'Organization credential rotation does not revoke independent local bindings.',
                'overlaps': rows, 'next_after': rows[-1]['id'] if more else None,
                'audit_events': events[:100], 'audit_events_truncated': len(events) > 100,
            }
            output = json.dumps(report, cls=DjangoJSONEncoder)
            if len(output.encode()) > 65536:
                raise CommandError('Inventory exceeds output bounds; use a smaller limit.')
        self.stdout.write(output)
