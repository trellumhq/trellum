"""A native Vertica measure lookup over exactly one business date."""
from datetime import date
import json
import re

import sqlglot
from sqlglot import exp


_FIELDS = ("relation", "date_column", "measure_column", "day")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_INSTRUCTIONS = "Use exactly relation, date_column, measure_column and day for the Vertica day lookup."

SCHEMA = {
    "type": "object",
    "description": (
        "Vertica only. Read one stored measure for an exact date without rounding or aggregation. "
        "Use this instead of sql for a single-day stored measure, using the exact names discovered in the catalog. "
        "Select this as a final read when it answers the question. Trellum sends the checked answer "
        "automatically when one row matches the current request. Empty or duplicate results need further review."
    ),
    "properties": {
        "relation": {"type": "string", "description": "Exact schema.table."},
        "date_column": {"type": "string", "description": "Exact source DATE column."},
        "measure_column": {"type": "string", "description": "Exact stored numeric measure column."},
        "day": {"type": "string", "description": "YYYY-MM-DD or today (the source database's CURRENT_DATE)."},
    },
    "required": list(_FIELDS),
    "additionalProperties": False,
}


def lookup_sql(spec):
    if (not isinstance(spec, dict) or set(spec) != set(_FIELDS)
            or not all(isinstance(spec[field], str) for field in _FIELDS)):
        raise ValueError(_INSTRUCTIONS)
    relation = spec["relation"].split(".")
    day_column, measure, day = (spec[name] for name in _FIELDS[1:])
    if (len(relation) != 2 or not all(_IDENTIFIER.fullmatch(name) for name in (*relation, day_column, measure))
            or day_column.lower() == measure.lower()):
        raise ValueError("Use exact schema.table and distinct unqualified date and measure identifiers.")
    if day == "today":
        predicate = "CURRENT_DATE"
    else:
        try:
            if len(day) != 10 or date.fromisoformat(day).isoformat() != day:
                raise ValueError
        except ValueError:
            raise ValueError("Use YYYY-MM-DD or today for the lookup day.") from None
        predicate = f"DATE '{day}'"
    schema, table = relation
    return f'SELECT "{day_column}", "{measure}" FROM "{schema}"."{table}" WHERE "{day_column}" = {predicate} LIMIT 2'


def catalog_lookup(result, state, source_name):
    """Suggest one native read, never execute a query or grant access from metadata."""
    from . import source_observation as observation

    if (not isinstance(state, dict) or not isinstance(state.get("_answer_review"), dict)
            or not isinstance(state.get("transcript"), list) or not isinstance(result.get("rows"), list)
            or result.get("truncated") is not False or result.get("preview_truncated") is not False
            or result.get("columns") != ["table_schema", "table_name", "column_name", "data_type", "ordinal_position"]):
        return None
    scope = observation.observation_scope(state)
    if not scope:
        return None
    day, metric = observation._requested_day(scope, result.get("executed_at"))
    if day is None:
        return None
    requested = observation._metric_words(metric, source_name)
    relations = {}
    for row in result["rows"]:
        if (not isinstance(row, list) or len(row) != 5 or not all(isinstance(s, str) for s in row[:4])
                or not all(_IDENTIFIER.fullmatch(s) for s in row[:3])):
            return None
        schema, table, column, kind, _ = row
        dates, measures = relations.setdefault((schema, table), ([], []))
        if kind.strip().lower() == "date":
            dates.append(column)
        elif observation._CATALOG_NUMERIC.fullmatch(kind.strip()):
            words = column.lower().split("_")
            if words[-1] in observation._CURRENCIES and words[-1] not in requested:
                words.pop()
            if set(words) == requested and observation._matches_measure(requested, column):
                measures.append(column)
    # An all-time rollup can expose the same measure without any day.
    # Pair fields only within a single relation and never break a tie.
    candidates = [(relation, dates, measures) for relation, (dates, measures) in relations.items()
                  if dates and measures]
    if len(candidates) != 1:
        return None
    relation, dates, measures = candidates[0]
    if len(dates) != 1 or len(measures) != 1:
        return None
    spec = dict(relation=".".join(relation), date_column=dates[0], measure_column=measures[0],
                day="today" if re.search(r"\btoday\b", scope, re.I) else day.isoformat())
    try:
        lookup_sql(spec)
    except ValueError:
        return None
    return spec


def correction(sql, state, source_name):
    """Keep single-day lookups from dropping the date, rounding, or hiding duplicates."""
    from django.utils import timezone
    from .source_observation import observation_scope, _metric_words, _matches_measure, _requested_day

    review = state.get("_answer_review")
    if not isinstance(review, dict):
        return None
    scope = observation_scope(state)
    if scope is None:
        return None
    day, metric_request = _requested_day(scope, timezone.now().isoformat())
    if day is None:
        return None
    try:
        query = sqlglot.parse_one(sql, read="postgres")
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return None
    if (not isinstance(query, exp.Select) or not 1 <= len(query.expressions) <= 2
            or any(value for key, value in query.args.items()
                   if key not in {"expressions", "from_", "where", "order", "limit", "group"})):
        return None
    origin, where = query.args.get("from_"), query.args.get("where")
    if not origin or not isinstance(origin.this, exp.Table):
        return None
    table = origin.this
    if table.catalog or not table.db:
        return None
    from .source_observation import _source_clock
    group = query.args.get("group")
    clock_only = (where and isinstance(where.this, exp.EQ)
                  and _source_clock(where.this.left) and _source_clock(where.this.right))
    clock_group = (group and len(group.expressions) == 1 and group.expressions[0] == exp.Literal.number(1)
                   and _source_clock(query.expressions[0].unalias()))
    if (not where or clock_only) and (not group or clock_group):
        # A constant date in SELECT labels a total. It never restricts the rows.
        requested = _metric_words(metric_request, source_name)
        for expression in query.expressions:
            field = expression.unalias()
            if isinstance(field, exp.Round):
                field = field.this
            if (isinstance(field, exp.Sum) and isinstance(field.this, exp.Column)
                    and field.this.table in {"", table.alias_or_name}
                    and _matches_measure(requested, field.this.name, total=True)):
                return ("An unfiltered SUM would combine every date. The user asked about one day. "
                        "Call describe_source with search set to the qualified daily relation name to find its "
                        "date column. Use the suggested day_lookup or filter that column in WHERE for the requested day.")
    if not where or not isinstance(where.this, exp.EQ):
        return None

    day_column, value = where.this.left, where.this.right
    if isinstance(value, exp.Column):
        day_column, value = value, day_column
    if (not isinstance(day_column, exp.Column) or day_column.table not in {"", table.alias_or_name}
            or not re.search(r"(^|_)(?:date|day)($|_)", day_column.name, re.I)):
        return None
    if isinstance(value, exp.Cast) and value.to == exp.DataType.build("DATE"):
        value = value.this
    if isinstance(value, exp.CurrentDate) and re.search(r"\btoday\b", scope, re.I):
        lookup_day = "today"
    elif isinstance(value, exp.Literal) and value.is_string and value.this == day.isoformat():
        lookup_day = day.isoformat()
    else:
        return None

    projections = [field.unalias() for field in query.expressions if field.unalias() != day_column]
    if len(projections) != 1:
        return None
    field, = projections
    rounded = isinstance(field, exp.Round)
    if rounded:
        field = field.this
        if type(field) is exp.Cast and field.to.this == exp.DataType.Type.DECIMAL:
            # Suggest the original stored column. Never certify the rounded value.
            field = field.this
    limit = query.args.get("limit")
    limited = isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal) and limit.expression.this == "1"
    group = query.args.get("group")
    if isinstance(field, exp.Sum):
        if (group and (set(group.args) != {"expressions"} or group.expressions != [day_column])):
            return None
        measure = field.this
        if (rounded and isinstance(measure, exp.Column) and measure.table in {"", table.alias_or_name}
                and _matches_measure(_metric_words(metric_request, source_name), measure.name, total=True)):
            return ("Rounding hides the exact aggregate. Retry query_source with the same source_id, "
                    "date filter and SUM over the original column. Remove ROUND, numeric casts and LIMIT. "
                    "Keep the original day column in SELECT and GROUP BY. Trellum formats the exact result.")
        return None
    if group:
        return None
    if (not (rounded or limited) or not isinstance(field, exp.Column)
            or field.table not in {"", table.alias_or_name}
            or not _matches_measure(_metric_words(metric_request, source_name), field.name)):
        return None
    spec = dict(relation=f"{table.db}.{table.name}", date_column=day_column.name, measure_column=field.name, day=lookup_day)
    try:
        lookup_sql(spec)
    except ValueError:
        return None
    return ("Rounding or LIMIT 1 can hide the exact stored value or duplicate rows. "
            "Retry query_source alone with the same source_id, omit sql, and set day_lookup to " + json.dumps(spec) + ".")
