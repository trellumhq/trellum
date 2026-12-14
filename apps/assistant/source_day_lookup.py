"""A native Vertica measure lookup over exactly one business date."""
from datetime import date
import re


_FIELDS = ("relation", "date_column", "measure_column", "day")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_INSTRUCTIONS = "Use exactly relation, date_column, measure_column and day for the Vertica day lookup."

SCHEMA = {
    "type": "object",
    "description": (
        "Optional Vertica shorthand. Read one stored measure for an exact date without rounding or aggregation, "
        "using exact schema.table and column names discovered in the catalog."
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
