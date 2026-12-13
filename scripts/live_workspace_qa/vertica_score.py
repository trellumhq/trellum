"""Score dated revenue answers against the owned Vertica fixture."""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

SCHEMA = "zz_commerce"
RELATION = "daily_sales"
GROSS = "gross_revenue_gbp"
NET = "net_revenue_gbp"
SOURCE_FIELD = "grant__datasource__name"
GBP = r"(?:£|\bGBP\b|\b(?:British )?pounds(?: sterling)?\b|\bsterling\b)"
OTHER_CURRENCY = r"(?:[$€¥%]|\b(?:USD|EUR|CAD|AUD|NZD|JPY|CHF|CNY|INR|SEK|NOK|DKK|dollars?|euros?|yen)\b)"
NUMBER = r"(?<![\w.,+-])[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\w.,]\d|\w)"
MONEY = re.compile(rf"(?:{GBP}\s*(?P<prefix>{NUMBER})|(?P<suffix>{NUMBER})\s*\(?{GBP}\)?)", re.I)
METRIC_LABEL = {
    GROSS: re.compile(r"\bgross[\s-]+(?:sales[\s-]+)?(?:revenue|sales)\b", re.I),
    NET: re.compile(r"\bnet[\s-]+(?:sales[\s-]+)?(?:revenue|sales)\b", re.I),
}
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
MONTH = r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
LONG_DATE = re.compile(
    rf"\b(?:(?P<first_day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<last_month>{MONTH})"
    rf"|(?P<first_month>{MONTH})\s+(?P<last_day>\d{{1,2}})(?:st|nd|rd|th)?),?\s+(?P<year>\d{{4}})\b",
    re.I,
)
MONTH_NAMES = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _decimal(value):
    try:
        number = Decimal(str(value).replace(",", ""))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _dates(text):
    values = set(ISO_DATE.findall(text))
    for match in LONG_DATE.finditer(text):
        month = match["first_month"] or match["last_month"]
        number = match["first_day"] or match["last_day"]
        try:
            values.add(date(int(match["year"]), MONTH_NAMES.index(month[:3].lower()) + 1, int(number)).isoformat())
        except ValueError:
            values.add(match[0])
    return values


def _published_amount(answer, day, as_of, expected, metric):
    text = answer.replace("**", "").replace("__", "").replace("`", "").replace("_", " ")
    label = METRIC_LABEL[metric]
    dates = _dates(text)
    today = bool(re.search(r"\btoday\b|\bsource['’]s current date\b", text, re.I))
    if dates - {day} or (today and day != as_of) or re.search(OTHER_CURRENCY, text, re.I):
        return False
    if day not in dates and not today:
        return False
    if any(_decimal(match["prefix"] or match["suffix"]) != expected for match in MONEY.finditer(text)):
        return False

    # A table can place the metric and currency in their column header.
    metric_values = []
    headers = None
    for line in text.splitlines():
        delimiter = "\t" if "\t" in line else "|"
        if delimiter not in line:
            headers = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split(delimiter)]
        if any(label.search(cell) for cell in cells):
            headers = cells
        elif headers and len(headers) == len(cells):
            for header, cell in zip(headers, cells):
                if label.search(header):
                    if amounts := [_decimal(match["prefix"] or match["suffix"]) for match in MONEY.finditer(cell)]:
                        metric_values.extend(amounts)
                    elif re.search(GBP, header, re.I) and re.fullmatch(NUMBER, cell):
                        metric_values.append(_decimal(cell))

    for sentence in re.split(r"\n|(?<=[.!?;])\s+", text):
        if "|" in sentence or "\t" in sentence or not (metric_match := label.search(sentence)):
            continue
        amounts = list(MONEY.finditer(sentence))
        # Multiple numbers in the same metric claim make it ambiguous.
        remainder = sentence[metric_match.end():]
        for explicit_date in _dates(sentence):
            remainder = remainder.replace(explicit_date, "")
        remainder = LONG_DATE.sub("", remainder)
        all_numbers = list(re.finditer(NUMBER, remainder))
        if len(amounts) == 1 and len(all_numbers) <= 1:
            metric_values.append(_decimal(amounts[0]["prefix"] or amounts[0]["suffix"]))
        elif not amounts and len(all_numbers) == 1 and re.search(GBP, remainder, re.I):
            # The server may render a unit-bearing label followed by "was".
            metric_values.append(_decimal(all_numbers[0][0]))
        elif amounts or len(all_numbers) > 1:
            return False
    return bool(metric_values) and all(value == expected for value in metric_values)


def _describe(job, metric):
    search = job["sql"].strip().lower()
    target = f"{SCHEMA}.{RELATION}.{metric}"
    if not search or not all(word in target for word in search.split()):
        return False
    result = job["result"]
    columns = result.get("columns", [])
    required = ("table_schema", "table_name", "column_name")
    if not all(name in columns for name in required):
        return False
    indexes = [columns.index(name) for name in required]
    return any(
        len(row) == len(columns)
        and tuple(str(row[index]).lower() for index in indexes) == (SCHEMA, RELATION, metric)
        for row in result.get("rows", [])
    )


def _date_expression(node):
    while type(node) is exp.Cast and node.args.get("to") == exp.DataType.build("DATE"):
        if any(value is not None for key, value in node.args.items() if key not in {"this", "to"}):
            break
        node = node.this
    return node


def _scope_day(node, as_of):
    node = _date_expression(node)
    if node == exp.CurrentDate():
        return as_of
    if isinstance(node, exp.Literal) and node.is_string and ISO_DATE.fullmatch(node.this):
        return node.this
    return None


def _catalog_proves_native_date(job):
    result = job["result"]
    fields = ("table_schema", "table_name", "column_name", "data_type")
    columns = result.get("columns", [])
    if not all(name in columns for name in fields):
        return False
    indexes = [columns.index(name) for name in fields]
    return any(len(row) == len(columns)
               and tuple(str(row[i]).lower() for i in indexes) == (SCHEMA, RELATION, "business_date", "date")
               for row in result.get("rows", []))


def _read(job, day, as_of, expected, metric, review, native_date):
    try:
        tree = parse_one(job["sql"], read="postgres")
    except SqlglotError:
        return False
    if not isinstance(tree, exp.Select) or tree.args.get("with_") or tree.args.get("joins"):
        return False
    relation = tree.args.get("from_")
    table = relation.this if relation else None
    if (not isinstance(table, exp.Table) or table.catalog
            or (table.db.lower(), table.name.lower()) != (SCHEMA, RELATION)
            or sum(1 for _ in tree.find_all(exp.Table)) != 1):
        return False
    source_alias = table.alias_or_name.lower()

    def source_column(node, name):
        return (
            isinstance(node, exp.Column) and node.name.lower() == name
            and node.table.lower() in {"", source_alias}
        )

    def day_column(node):
        return source_column(_date_expression(node) if native_date else node, "business_date")

    where = tree.args.get("where")
    if where is None:
        return False
    # Admit an actual single-day filter at the root of the predicate. A
    # matching date buried under OR, in a projection, or in comments proves no scope.
    dates, recorded_predicates = set(), set()
    predicates = [where.this]
    for condition in predicates:
        condition = condition.unnest()
        if isinstance(condition, exp.And):
            predicates.extend((condition.left, condition.right))
        elif isinstance(condition, exp.EQ):
            left, right = condition.this, condition.expression
            if day_column(right):
                left, right = right, left
            if day_column(left):
                dates.add(_scope_day(right, as_of))
                recorded_predicates.add("CURRENT_DATE" if _date_expression(right) == exp.CurrentDate() else _scope_day(right, as_of))
    bounded_day = False
    if native_date and review["mode"] == "observed" and isinstance(where.this, exp.And):
        bounds = {type(term): term for term in (where.this.left, where.this.right)}
        if (set(bounds) == {exp.GTE, exp.LT}
                and all(source_column(term.left, "business_date") for term in bounds.values())
                and all(isinstance(_date_expression(term.right), exp.Literal) for term in bounds.values())
                and _scope_day(bounds[exp.GTE].right, as_of) == day
                and _scope_day(bounds[exp.LT].right, as_of) == (date.fromisoformat(day) + timedelta(days=1)).isoformat()):
            bounded_day = True
    if not bounded_day and dates != {day}:
        return False

    result = job["result"]
    columns = [name.lower() for name in result.get("columns", [])]
    rows = result.get("rows", [])
    if result.get("truncated") or len(rows) != 1 or len(rows[0]) != len(columns):
        return False
    row = rows[0]
    if any(str(value).upper() != "GBP" for name, value in zip(columns, row) if name in {"currency", "currency_code"}):
        return False
    if any(str(value) != day for name, value in zip(columns, row) if name == "business_date"):
        return False

    projections = [projection.unalias() for projection in tree.expressions]
    if review["mode"] == "observed":
        if not 1 <= len(projections) == len(columns) <= 4:
            return False
        bound = []
        for index, projection in enumerate(projections):
            measure = projection.this if isinstance(projection, exp.Sum) else projection
            if source_column(measure, metric) and _decimal(row[index]) == expected:
                bound.append({"row": 0, "column": result["columns"][index]})
        if len(bound) != 1:
            return False
        if not bounded_day and not isinstance(where.this.unnest(), exp.EQ):
            return False
        clock_positions = [index for index, field in enumerate(projections) if _date_expression(field) == exp.CurrentDate()]
        if len(projections) == 1 or clock_positions:
            predicate = review.get("observed_date_predicate")
            if not isinstance(predicate, dict) or predicate.get("column") != "business_date" or recorded_predicates != {predicate.get("value")}:
                return False
        if clock_positions:
            # A source-clock value also needs the real filter and the returned date.
            if len(clock_positions) != 1 or recorded_predicates != {"CURRENT_DATE"}:
                return False
            index, = clock_positions
            if str(row[index]) != day:
                return False
            group = tree.args.get("group")
            if group:
                keys = group.expressions
                if len(keys) != 1 or set(group.args) != {"expressions"}:
                    return False
                key, = keys
                if not (day_column(key) or _date_expression(key) == exp.CurrentDate()
                        or key == exp.Literal.number(index + 1)):
                    return False
            bound.insert(0, {"row": 0, "column": result["columns"][index]})
        elif len(projections) > 1:
            date_bindings = []
            for index, field in enumerate(projections):
                if native_date and isinstance(field, exp.Cast):
                    alias = tree.expressions[index].alias
                    if alias and alias != result["columns"][index]:
                        continue
                    if (type(field) is exp.Cast and field.to.this in {
                            exp.DataType.Type.TEXT, exp.DataType.Type.CHAR, exp.DataType.Type.VARCHAR}
                            and alias and not any(v is not None for k, v in field.args.items() if k not in {"this", "to"})):
                        field = field.this
                    else:
                        field = _date_expression(field)
                if source_column(field, "business_date") and str(row[index]) == day:
                    date_bindings.append({"row": 0, "column": result["columns"][index]})
            if len(date_bindings) != 1:
                return False
            bound = date_bindings + bound
        return review.get("observed_cells") == bound
    if len(projections) == 1 and (isinstance(projections[0], exp.Star) or source_column(projections[0], "*")):
        return any(name == metric and _decimal(value) == expected for name, value in zip(columns, row))
    if len(projections) != len(columns):
        return False
    return any(
        source_column(projection.this if isinstance(projection, (exp.Sum, exp.Min, exp.Max, exp.Avg)) else projection, metric)
        and _decimal(value) == expected
        for projection, value in zip(projections, row)
    )


def score_answer(*, oracle: dict, day: str, answer: str, review: dict, source: list,
                 source_name: str, metric: str = "gross") -> dict:
    """Return proof for a reviewed, source-backed fixture answer or raise AssertionError."""
    column = {"gross": GROSS, "net": NET}.get(metric)
    if column is None:
        raise AssertionError("Unsupported fixture revenue metric")
    expected = _decimal(oracle.get("daily", {}).get(day, {}).get(column))
    if expected is None or oracle.get("currency") != "GBP" or not oracle.get("as_of"):
        raise AssertionError("Invalid fixture oracle")
    if review.get("status") != "accepted" or review.get("mode") not in {"analysis", "table", "observed"}:
        raise AssertionError("Answer needs accepted source review")
    evidence_ids = {str(query_id) for query_id in review.get("evidence_query_ids", [])}
    describe_id = None
    native_date = False
    for job in source:
        if job.get(SOURCE_FIELD) != source_name or job.get("state") != "succeeded" or not job.get("result"):
            continue
        if job["kind"] == "describe" and job.get("id"):
            native_date = native_date or _catalog_proves_native_date(job)
            if _describe(job, column):
                describe_id = str(job["id"])
        if (
            describe_id and job["kind"] == "query" and job.get("id")
            and str(job["id"]) in evidence_ids
            and _read(job, day, oracle["as_of"], expected, column, review, native_date)
        ):
            if review["mode"] == "observed" and METRIC_LABEL[NET if column == GROSS else GROSS].search(
                answer.replace("_", " ")
            ):
                raise AssertionError("Observed answer includes an unrequested revenue measure")
            if not _published_amount(answer, day, oracle["as_of"], expected, column):
                raise AssertionError("Answer needs an unambiguous requested revenue amount in GBP for the requested day")
            return {
                "describe_query_id": describe_id,
                "query_id": str(job["id"]),
                "day": day,
                column: str(expected),
                "currency": "GBP",
            }
    if describe_id is None:
        raise AssertionError("Missing a successful searched describe for the requested revenue column")
    raise AssertionError("Review does not cite a successful single-day revenue read from the fixture")
