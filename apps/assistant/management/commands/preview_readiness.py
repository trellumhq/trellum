"""Explicit operator execution probe, separate from public health routes."""
from django.core.management.base import BaseCommand

from apps.assistant.preview_readiness import main


class Command(BaseCommand):
    help = 'Probe the fixed trusted preview installation and namespace profile (35 second limit).'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--installation-only', action='store_true',
                            help='Inspect package identity without testing execution readiness.')

    def handle(self, *args, **options):
        if main(installation_only=options['installation_only']):
            raise SystemExit(1)
