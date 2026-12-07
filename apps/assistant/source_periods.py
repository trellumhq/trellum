"""Fixed PostgreSQL comparison for an additive measure and a calendar DATE."""
import re
from datetime import date

COMPARISON_COLUMNS = ("previous_start", "previous_end", "previous_total", "current_start", "current_end",
                      "current_total", "change", "change_pct")

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9$]{0,62}", re.ASCII)


def measure_label(column):
    words = column.split("_")
    if words[-1].lower() in {"usd", "eur", "gbp"}:
        words[-1] = words[-1].upper()
    label = " ".join(words)
    return label[:1].upper() + label[1:]


def _identifier(name):
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
        raise ValueError("Use simple PostgreSQL identifiers from the source schema.")
    return '"' + name + '"'


def comparison_sql(args):
    required = {"source_id", "relation", "date_column", "value_column", "days"}
    if not required <= args.keys() <= required | {"end_date"}:
        raise ValueError("Specify one relation, DATE column, numeric value column and period length.")
    if type(args["source_id"]) is not int or args["source_id"] < 1:
        raise ValueError("Use an authorized numeric PostgreSQL source ID.")
    parts = args["relation"].split(".") if isinstance(args["relation"], str) else []
    if len(parts) != 2:
        raise ValueError("Use a schema-qualified PostgreSQL relation.")
    relation = ".".join(_identifier(part) for part in parts)
    day = "s." + _identifier(args["date_column"])
    value = "s." + _identifier(args["value_column"])
    days = args["days"]
    if type(days) is not int or not 1 <= days <= 366:
        raise ValueError("Use a whole period length between 1 and 366 days.")
    anchor = f"SELECT COALESCE(MAX({day}), CAST(NULL AS DATE)) AS last_day FROM {relation} AS s"
    if "end_date" in args:
        end = args["end_date"]
        try:
            if date.fromisoformat(end).isoformat() != end:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("Use an ISO end date in YYYY-MM-DD format.") from None
        anchor = f"SELECT DATE '{end}' AS last_day"

    # Adding zero days and comparing to a DATE also rejects timestamp and
    # non-date inputs. SUM is applied to the original measure without coercion.
    return f"""
        WITH anchor AS ({anchor}),
        bounds AS (
            SELECT last_day - {2 * days - 1} AS previous_start, last_day - {days} AS previous_end,
                   last_day - {days - 1} AS current_start, last_day AS current_end FROM anchor
        ),
        totals AS (
            SELECT {day} + 0 >= b.current_start AS is_current,
                   CASE WHEN COUNT(*) = COUNT({value}) THEN SUM({value}) END AS total
            FROM bounds AS b JOIN {relation} AS s
              ON {day} BETWEEN b.previous_start AND b.current_end
            GROUP BY {day} + 0 >= b.current_start
        )
        SELECT previous_start, previous_end, p.total AS previous_total,
               current_start, current_end, c.total AS current_total,
               c.total - p.total AS change,
               CASE WHEN p.total > 0 THEN ROUND(CAST(c.total - p.total AS NUMERIC) * 100 / CAST(p.total AS NUMERIC), 2) END AS change_pct
        FROM bounds LEFT JOIN totals AS p ON p.is_current = FALSE
                    LEFT JOIN totals AS c ON c.is_current = TRUE
    """
