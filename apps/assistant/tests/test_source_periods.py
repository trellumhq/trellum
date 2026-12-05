"""Fixed source comparison accepts identifiers and executes with PostgreSQL date semantics."""
from decimal import Decimal
import pytest

from apps.assistant.source_periods import COMPARISON_COLUMNS, comparison_sql
from trellum.data.assistant_query import QueryRejected, execute_query, validate_query
from trellum.testing.test_assistant_query_postgres import source  # noqa: F401

ARGS = {"source_id": 1, "relation": "analytics.period_test", "date_column": "Day", "value_column": "Amount", "days": 7}


@pytest.mark.parametrize("overrides", [
    {"relation": "analytics.period_test; DROP TABLE x"}, {"date_column": 'd" FROM secrets'},
    {"value_column": "SUM(amount)"}, {"days": True}, {"days": 0}, {"days": 367},
    {"end_date": "2026-02-31"}, {"end_date": "20260101"}, {"filter": "channel='online'"},
])
def test_comparison_rejects_unsupported_inputs(overrides):
    with pytest.raises(ValueError):
        comparison_sql({**ARGS, **overrides})


@pytest.mark.heavy
def test_postgres_period_bounds_and_unknown_totals(source):
    import psycopg
    reader, admin = source
    with psycopg.connect(**admin, autocommit=True) as conn:
        conn.execute('CREATE TABLE analytics.period_test ("Day" date, "Amount" numeric)')
        conn.execute('GRANT SELECT ON analytics.period_test TO assistant_reader')

        def compare(**kwargs):
            sql = comparison_sql({**ARGS, **kwargs})
            result = execute_query(reader, sql, ["analytics.period_test"])
            assert result["columns"] == list(COMPARISON_COLUMNS) and len(result["rows"]) == 1
            return result["rows"][0]

        assert compare() == [None] * 8
        conn.execute("""INSERT INTO analytics.period_test VALUES
                      ('2026-01-01', 900), ('2026-01-02', 20), ('2026-01-08', 10),
                      ('2026-01-09', 20), ('2026-01-15', 40)""")
        row = compare()
        assert row[:2] == ["2026-01-02", "2026-01-08"] and row[3:5] == ["2026-01-09", "2026-01-15"]
        assert [Decimal(str(row[i])) for i in (2, 5, 6, 7)] == [30, 60, 30, 100]
        row = compare(end_date="2026-01-22")
        assert row[2] == 60 and row[5:] == [None] * 3
        conn.execute("""INSERT INTO analytics.period_test VALUES ('2026-01-02', -30)""")
        row = compare()
        assert row[2] == 0 and row[5:] == [60, 60, None]
        conn.execute("""INSERT INTO analytics.period_test VALUES ('2026-01-10', NULL)""")
        assert compare()[5:] == [None] * 3

    with pytest.raises(QueryRejected):
        validate_query(comparison_sql(ARGS), ["analytics.other"])
