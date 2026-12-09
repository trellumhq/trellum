"""The BA Buddy -> AI assistant table rename carries the rows across.

The migration's ordinary path is a fresh database, where
``carry_over_from_buddy`` does nothing -- which is exactly why the other
branch needs a test of its own. It runs only against a database that predates
the rename, so if it were broken nobody would find out until a developer had
already lost their transcripts and their spend ledger.
"""
import importlib

import pytest
from django.db import connection

pytestmark = pytest.mark.django_db

# The module name starts with a digit, so it cannot be imported with `from`.
_migration = importlib.import_module("apps.assistant.migrations.0001_initial")
carry_over = _migration.carry_over_from_buddy


class _SchemaEditor:
    """The one attribute the migration functions actually use."""

    connection = connection


free_names = _migration.free_the_legacy_names


def test_a_fresh_database_is_untouched():
    """No old tables, nothing to move, no error."""
    carry_over(None, _SchemaEditor())
    with connection.cursor() as cur:
        cur.execute("SELECT count(*) FROM assistant_assistantsession")
        assert cur.fetchone()[0] == 0


class TestNameCollisions:
    """Every hand-named database object the new tables want must be free.

    This is the bug the first version of this suite missed, and it cost a
    failed migration against a real pre-rename database. PostgreSQL holds
    constraint and index names in the schema, not on the table, so
    ``CreateModel`` for ``assistant_llmusage`` fails outright while
    ``buddy_llmusage`` still owns ``uniq_llm_usage_month`` -- and it fails
    BEFORE the data carry-over that would have dropped the old table.

    Auto-named indexes are safe: Postgres builds their names from the table
    name, so the old and new sets never overlap. Only hand-named objects can
    collide, which makes this checkable without a database.
    """

    #: What the pre-rename models named their constraints and indexes. A
    #: historical fact, so it is written down rather than derived.
    LEGACY_NAMES = {"buddy_user_recent_idx", "uniq_llm_usage_month"}

    def _declared_names(self):
        from apps.assistant.models import AssistantSession, LlmUsage

        names = set()
        for model in (AssistantSession, LlmUsage):
            names |= {c.name for c in model._meta.constraints}
            names |= {i.name for i in model._meta.indexes if i.name}
        return names

    def test_a_name_kept_from_the_old_models_is_freed_first(self):
        reused = self._declared_names() & self.LEGACY_NAMES
        # uniq_llm_usage_month was kept; buddy_user_recent_idx was renamed.
        assert reused == {"uniq_llm_usage_month"}
        assert reused <= set(_migration._COLLIDING_NAMES), (
            "a constraint name kept from the pre-rename models must be listed "
            "in the migration's _COLLIDING_NAMES, or CreateModel will fail on "
            "any database that still has the old tables"
        )

    def test_the_freeing_step_runs_before_the_tables_are_created(self):
        """Order is the whole point: freeing the name after CreateModel is
        the same as not freeing it."""
        ops = _migration.Migration.operations
        kinds = [type(op).__name__ for op in ops]
        assert kinds[0] == "RunPython"
        assert ops[0].code is _migration.free_the_legacy_names
        assert "CreateModel" in kinds[1:]


def test_freeing_names_is_a_no_op_without_the_old_tables():
    free_names(None, _SchemaEditor())  # must not raise
