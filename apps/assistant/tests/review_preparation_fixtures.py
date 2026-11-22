"""Synthetic trusted network seam; the actual durable review worker still runs."""
from unittest.mock import patch

import pytest

from apps.assistant import remote_verify_process, review_preparation
from apps.assistant.tests.test_remote_verification import PROOF


@pytest.fixture
def automatic_reviews():
    def result(request, *, alive):
        assert alive()
        return {'state': 'success', 'proof': PROOF | {'path': 'reports/' + request['slug']}}
    with patch.object(remote_verify_process, 'run', side_effect=result):
        thread = review_preparation.start_for_worker(is_runner=True, pools=[])
        try:
            yield thread
        finally:
            thread.stop()
