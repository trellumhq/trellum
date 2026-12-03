"""Only bounded reviewed presentation fields become studio-owned metadata."""
from datetime import datetime, timezone

import pytest
from django.utils.dateparse import parse_datetime

from apps.assistant.work import WorkError
from apps.reports.native_metadata import project


def test_native_projection_preserves_display_and_excludes_source_configuration():
    stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
    metadata, availability = project({'slug': 'frozen', 'name': 'Frozen', 'description': 'Summary',
        'category': 'Operations', 'tags': ['Daily'], 'hidden': True, 'expires_at': stamp,
        'expiry_timezone': 'UTC', 'display': {'priority': 7, 'other': 'not presentation metadata'},
        'data_sources': [{'query': 'SELECT private'}], 'schedule': {'cron': '* * * * *'},
        'raw_records': ['private source data']})
    assert set(metadata) == {'slug', 'name', 'description', 'category', 'tags', 'hidden',
        'expires_at', 'expiry_timezone', 'kind', 'display'}
    assert metadata['display'] == {'priority': 7}
    assert metadata['hidden'] is True and parse_datetime(metadata['expires_at']) == stamp
    assert availability == {'expires_at': stamp, 'expiry_timezone': 'UTC'}


@pytest.mark.parametrize('config', [{'display': []}, {'display': {'priority': 2 ** 32}},
    {'expires_at': '2026-12-01'}, {'expires_at': '2026-99-01T00:00:00+00:00'}, {'hidden': 1}, {'tags': 'tag'}, {'name': float('nan')}])
def test_unsupported_native_metadata_refuses(config):
    with pytest.raises(WorkError):
        project(config)
