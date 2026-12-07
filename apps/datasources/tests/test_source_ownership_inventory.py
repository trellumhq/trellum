import io
import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.core.models import AuditLog
from apps.datasources.models import DataSource
from apps.orgs.models import Organization


pytestmark = pytest.mark.django_db


def inventory(org, **kwargs):
    output = io.StringIO()
    call_command('source_ownership_inventory', org=org.slug, stdout=output, **kwargs)
    return json.loads(output.getvalue())


def test_inventory_is_paged_tenant_scoped_and_never_loads_secrets(org, studio):
    for name in ('first', 'second'):
        DataSource.objects.create(org=org, name=name, type='postgres',
                                  credentials={'password': 'shared-secret-must-not-leak'})
        DataSource.objects.create(studio=studio, name=name, type='postgres',
                                  credentials={'password': 'local-secret-must-not-leak'})
    other = Organization.objects.create(slug='inventory-other', name='Other')
    DataSource.objects.create(org=other, name='not-in-organization', type='postgres')
    sources_before = list(DataSource.objects.values_list('pk', 'updated_at'))
    audit_before = AuditLog.objects.count()
    with CaptureQueriesContext(connection) as queries:
        first = inventory(org, limit=1)
    assert first['read_only'] and len(first['overlaps']) == 1 and first['next_after']
    assert not any('credentials' in q['sql'].lower() for q in queries.captured_queries)
    second = inventory(org, limit=1, after=first['next_after'])
    assert len(second['overlaps']) == 1 and second['next_after'] is None
    assert first['overlaps'][0]['id'] != second['overlaps'][0]['id']
    assert 'secret-must-not-leak' not in json.dumps([first, second])
    assert list(DataSource.objects.values_list('pk', 'updated_at')) == sources_before
    assert AuditLog.objects.count() == audit_before


def test_inventory_reports_audit_pointers_without_metadata(org, studio):
    shared = DataSource.objects.create(org=org, name='warehouse', type='postgres')
    DataSource.objects.create(studio=studio, name='warehouse', type='postgres')
    event = AuditLog.objects.create(org=org, action='datasource.update',
                                   target_type='datasources.datasource', target_id=str(shared.pk),
                                   metadata={'value': 'private-audit-content'})
    result = inventory(org)
    assert result['audit_events'][0]['id'] == event.pk
    assert 'private-audit-content' not in json.dumps(result)
    assert 'metadata' not in result['audit_events'][0]
    assert result['overlaps'][0]['shared_source_id'] == shared.pk


@pytest.mark.parametrize('arguments', [{'limit': 0}, {'limit': 101}, {'after': -1}, {'after': 2**64}])
def test_inventory_rejects_invalid_bounds(org, arguments):
    with pytest.raises(CommandError):
        inventory(org, **arguments)
