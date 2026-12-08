"""Real governed Vertica reads, selected only by the integration engine lane."""
import pytest


def test_disposable_vertica_chat_reader():
    """Explicit opt-in only: dedicated disposable DB with existing reader table.

    No image pull or production fallback. The parent test environment supplies
    configuration; the actual client receives credentials solely on bounded stdin.
    """
    import json
    import os
    if os.environ.get('TRELLUM_TEST_VERTICA_DISPOSABLE') != '1':
        pytest.fail('Selected Vertica Chat qualification requires an explicitly supplied disposable reader.')
    from trellum.data.assistant_sql import executor_for
    info = json.loads(os.environ['TRELLUM_TEST_VERTICA_CONNECTION'])
    relation = os.environ['TRELLUM_TEST_VERTICA_RELATION']
    result = executor_for('vertica').execute_query(info, 'SELECT count(*) FROM '+relation, [relation], timeout_seconds=5)
    assert result['columns'] and len(result['rows']) == 1
    assert executor_for('vertica').describe_source(info,[relation],timeout_seconds=5)['rows']

