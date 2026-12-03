# ruff: noqa: F401,F811
"""Heavy metadata bound: page size never decrypts native payloads or adds row IO."""
import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from apps.assistant.tests.test_native_activation_access import (
    promote, ready, native, make_review, backend, ctx, fast_renderer, installed_package, trusted_install,
    action_authority, source_context, succeeded_query, prepare,
)
from apps.reports.catalog import registry_page_payload
from apps.reports.models import Report
from apps.reports.native_models import NativeReportArtifact

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.heavy]


def test_native_catalog_metadata_page_has_flat_queries_and_no_decrypt(ready, settings):
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = True
    _, artifact = promote(ready)
    studio = ready[0]['studio']
    def page():
        request = RequestFactory().get('/')
        request.user, request.studio, request.org = ready[0]['actor'], studio, studio.org
        with patch('apps.core.crypto.decrypt_str', side_effect=AssertionError('metadata decrypted payload')):
            with CaptureQueriesContext(connection) as queries:
                payload = registry_page_payload(request, {'limit': '25'})
        assert all('"reports_nativereportartifact"."content"' not in q['sql'] for q in queries)
        return payload, len(queries)
    first, initial_queries = page()
    assert len(first['reports']) == 1
    # Synthetic metadata-only registrations isolate the SQL page-size bound;
    # they are not evidence of publication or an alternate import interface.
    for i in range(24):
        report = Report.objects.create(studio=studio, slug='metrics' if i == 0 else f'bounded-{i}',
            name=f'Bounded {i}', tags=['metrics'] if i == 0 else [])
        NativeReportArtifact.objects.create(report=report, receipt_identity=uuid.uuid4(),
            renderer=artifact.renderer, content={}, content_digest=artifact.content_digest,
            byte_count=artifact.byte_count, commit=artifact.commit, tree=artifact.tree,
            review_digest=artifact.review_digest)
    payload, final_queries = page()
    assert len(payload['reports']) == 25
    assert all(row['native'] and row['has_output'] and not row['metrics_report'] for row in payload['reports'])
    assert initial_queries == final_queries <= 16
