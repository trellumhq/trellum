"""Measure one bounded page of legacy chat accounting without deleting content."""
from django.core.management.base import BaseCommand
from apps.assistant.storage import backfill


class Command(BaseCommand):
    help = 'Measure a bounded legacy chat storage page. Repeat until complete.'

    def add_arguments(self, parser):
        parser.add_argument('--organization', type=int, required=True)
        parser.add_argument('--max-rows', type=int, default=25)
        parser.add_argument('--deadline-seconds', type=float, default=2)

    def handle(self, **options):
        self.stdout.write(str(backfill(org_id=options['organization'], max_rows=options['max_rows'],
            deadline_seconds=options['deadline_seconds'])))
