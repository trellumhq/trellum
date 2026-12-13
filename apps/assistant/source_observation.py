"""Render one dated SQL measure as an observed source result."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re

import sqlglot
from sqlglot import exp
from django.core.exceptions import PermissionDenied

from . import answer_review, grounded_chat, source_presentation, source_queries, source_tools
from .purposes import WORKSPACE

MODE = "observed"
INSTRUCTION = (
    'To report just the dated measure returned by this query, call submit_answer alone with {"mode":"observed"}. '
    'Send no other fields. Trellum renders the exact measure, date and source. '
    'Use analysis for interpretation or clarification when the query does not answer the question.'
)
_MAX_COLUMNS = 4
_MEASURE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")
_VALUE = re.compile(r"-?\d{1,32}(?:\.\d{1,16})?")
_CURRENCIES = {"gbp", "usd", "eur", "cad", "aud", "jpy", "cny", "chf", "inr", "sek", "nok", "dkk", "nzd"}
_COMPLEX_QUESTION = re.compile(
    r"\b(?:compar(?:e|ed|ing|ison)|vs\.?|versus|chang(?:e|ed)|difference|trend|growth|"
    r"increas(?:e|ed)|decreas(?:e|ed)|prior|previous|breakdown|forecast|and|or)\b", re.I
)


def offer(tool):
    spec = tool["input_schema"]
    properties = spec["properties"]
    mode = dict(properties["mode"], enum=[MODE, *properties["mode"]["enum"]])
    return dict(tool, description=INSTRUCTION + " " + tool["description"],
                input_schema=dict(spec, properties={**properties, "mode": mode}))


def _requested_day(prompt, executed_at):
    # Use the recorded UTC execution time, never the resume or delivery time.
    try:
        execution = datetime.fromisoformat(executed_at)
        if execution.utcoffset() is None:
            return None, prompt
        today = execution.astimezone(timezone.utc).date()
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", prompt)
        relative = re.findall(r"\b(?:today|yesterday)(?:['’]s)?\b", prompt, re.I)
        if len(dates) + len(relative) != 1:
            return None, prompt
        if dates:
            return date.fromisoformat(dates[0]), prompt.replace(dates[0], "", 1)
        word = relative[0]
        day = today if word.lower().startswith("today") else today - timedelta(days=1)
        return day, re.sub(re.escape(word), "", prompt, count=1, flags=re.I)
    except (TypeError, ValueError, OverflowError):
        return None, prompt


def _without_date_cast(expression):
    """Normalize only ordinary casts to DATE; callers still verify native type."""
    while (type(expression) is exp.Cast and expression.args.get("to") == exp.DataType.build("DATE")
           and not any(value is not None for key, value in expression.args.items() if key not in {"this", "to"})):
        expression = expression.this
    return expression


def _projected_day(expression):
    # A display-only cast is safe only with the native DATE catalog check
    # and the exact ISO date cell below. Never strip it from a predicate.
    if (type(expression) is exp.Cast and isinstance(expression.this, exp.Column)
            and expression.to.this in {exp.DataType.Type.VARCHAR, exp.DataType.Type.CHAR, exp.DataType.Type.TEXT}
            and not any(value is not None for key, value in expression.args.items() if key not in {"this", "to"})):
        return expression.this
    return _without_date_cast(expression)


def _projected_order(order, projections, day_column):
    """Allow plain ordering by projected names or SQL ordinals."""
    if order is None:
        return True
    for term in order.expressions:
        target = term.this
        if isinstance(target, exp.Literal) and target.is_int and 1 <= int(target.this) <= len(projections):
            continue
        if (_without_date_cast(target) == day_column
                and any(_without_date_cast(projection.unalias()) == day_column for projection in projections)):
            continue
        if isinstance(target, exp.Column) and any(
            target == projection.unalias()
            or (not target.table and target.name == projection.alias_or_name)
            for projection in projections
        ):
            continue
        return False
    return True


def _nonbinding_limit(limit, row_count):
    if limit is None:
        return True
    if not isinstance(limit, exp.Limit) or any(
        value for key, value in limit.args.items() if key != "expression"
    ):
        return False
    count = limit.expression
    return (isinstance(count, exp.Literal) and count.is_int
            and len(count.this) <= 19 and int(count.this) > row_count)


def _metric_words(prompt, source_name):
    # Compare literal request words with the SQL column, never its alias.
    name = source_name.replace("_", " ")
    prompt = re.sub(r"\b" + re.escape(name) + r"\b", "", prompt.replace("_", " "), flags=re.I)
    words = set(re.findall(r"[a-z0-9]+", prompt.lower()))
    filler = {"what", "is", "was", "were", "the", "a", "an", "for", "on", "in", "from", "with", "of",
              "how", "much", "many", "show", "give", "me", "tell", "please", "this", "source", "warehouse"}
    return words - filler


def _matches_measure(requested, column, *, total=False):
    actual = set(column.lower().split("_"))
    if total:
        actual |= {"total", "sum"}
    qualifiers = {"gross", "net", "adjusted", "projected", "actual"}
    return bool(requested - {"total", "sum"}) and requested <= actual and (qualifiers & actual) <= requested


def _source_clock(expression):
    expression = _without_date_cast(expression)
    return isinstance(expression, exp.CurrentDate) and not any(expression.args.values())


def _day_filter(predicate, day):
    """Return a single equality or the exact [day, next day) bounds on one DATE."""
    if isinstance(predicate, exp.EQ):
        left, right = predicate.left, predicate.right
        if isinstance(_without_date_cast(right), exp.Column):
            left, right = right, left
        return left, right, False
    if isinstance(predicate, exp.And) and day < date.max:
        lower, upper = predicate.left, predicate.right
        if isinstance(lower, exp.LT):
            lower, upper = upper, lower
        if (isinstance(lower, exp.GTE) and isinstance(upper, exp.LT)
                and lower.left == upper.left and isinstance(lower.left, exp.Column)
                and _without_date_cast(lower.right) == exp.Literal.string(day.isoformat())
                and _without_date_cast(upper.right) == exp.Literal.string((day + timedelta(days=1)).isoformat())):
            return lower.left, lower.right, True
    return None, None, False


def _simple_read(prov, prompt, lookup=None):
    """Match one exact day and column-derived measure to a narrow lookup."""
    day, metric_request = _requested_day(prompt, prov.get("executed_at"))
    if (day is None or len(prov["rows"]) != 1 or not isinstance(prov.get("query"), str)
            or not isinstance(prov.get("source_name"), str) or not prov["source_name"]):
        return None
    try:
        query = sqlglot.parse_one(prov["query"], read="postgres")
        if lookup is not None:
            from .source_day_lookup import lookup_sql

            expected = sqlglot.parse_one(lookup_sql(lookup), read="postgres")
            if expected != query:
                return None
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return None
    if (not isinstance(query, exp.Select) or not 1 <= len(query.expressions) <= _MAX_COLUMNS
            or sum(1 for _ in query.find_all(exp.Select)) != 1
            or sum(1 for _ in query.find_all(exp.Table)) != 1
            or any(value for key, value in query.args.items()
                   if key not in {"expressions", "from_", "where", "group", "order", "limit"})
            or not _nonbinding_limit(query.args.get("limit"), len(prov["rows"]))):
        return None
    where = query.args.get("where")
    if where is None:
        return None
    day_expression, value_expression, bounded_day = _day_filter(where.this, day)
    if day_expression is None:
        return None
    day_column = _without_date_cast(day_expression)
    day_value = _without_date_cast(value_expression)
    if (not isinstance(day_column, exp.Column)
            or lookup is None and not re.search(r"(^|_)(?:date|day)($|_)", day_column.name, re.I)):
        return None
    native_date_cast = day_expression != day_column
    order = query.args.get("order")
    if not _projected_order(order, query.expressions, day_column):
        return None
    if order is not None:
        native_date_cast |= any(term.this != day_column and _without_date_cast(term.this) == day_column
                                for term in order.expressions)
    current_date = _source_clock(day_value)
    if current_date:
        if not re.search(r"\btoday\b", prompt, re.I):
            return None
    elif not (isinstance(day_value, exp.Literal) and day_value.is_string and day_value.this == day.isoformat()):
        return None
    selected = [field.unalias() for field in query.expressions]
    if bounded_day and len(selected) < 2:
        return None  # The worker must also return the date as a bound cell.
    columns = prov["columns"]
    row, = prov["rows"]
    if len(selected) != len(columns):
        return None
    date_cell = None
    clock_projection = False
    date_index = None
    if len(selected) > 1:
        dates = [i for i, field in enumerate(selected)
                 if _projected_day(field) == day_column or current_date and _source_clock(field)]
        if len(dates) != 1:
            return None
        date_index, = dates
        if row[date_index] != day.isoformat():
            return None
        date_cell = columns[date_index]
        date_projection = selected[date_index]
        cast_projection = date_projection != day_column and _projected_day(date_projection) == day_column
        native_date_cast |= cast_projection
        clock_projection = _source_clock(date_projection)
        alias = query.expressions[date_index].alias
        if (cast_projection and not alias) or ((cast_projection or clock_projection) and alias and date_cell != alias):
            return None

    group = query.args.get("group")
    if group is not None:
        if set(group.args) != {"expressions"} or len(group.expressions) != 1:
            return None
        grouping, = group.expressions
        if isinstance(grouping, exp.Literal) and grouping.is_int:
            if date_index is None or grouping.this != str(date_index + 1):
                return None
        elif _without_date_cast(grouping) == day_column:
            native_date_cast |= grouping != day_column
        elif not clock_projection or grouping != selected[date_index]:
            return None

    requested = _metric_words(metric_request, prov["source_name"])
    matches = []
    for index, field in enumerate(selected):
        if index == date_index:
            continue
        total = isinstance(field, exp.Sum)
        measure = field.this if total else field
        if not isinstance(measure, exp.Column) or not _MEASURE.fullmatch(measure.name):
            return None
        if _matches_measure(requested, measure.name, total=total):
            matches.append((index, measure.name, total))
    if len(matches) != 1:
        return None
    measure_index, label, total = matches[0]
    amount = row[measure_index]
    if type(amount) not in (int, float, str) or not _VALUE.fullmatch(str(amount)):
        return None
    relation = next(query.find_all(exp.Table))
    return {
        "day": None if current_date and date_cell is None else day,
        "day_column": day_column.name,
        "relation": (relation.db, relation.name) if relation.db and not relation.catalog else None,
        "date_cell": date_cell,
        "clock_projection": clock_projection,
        "requires_native_date": native_date_cast or bounded_day,
        "measure_cell": columns[measure_index],
        "value": Decimal(str(amount)),
        "label": label,
        "total": total,
    }


def observation_scope(state, authorized_sources=()):
    transcript = state["transcript"]
    start = state["_answer_review"].get("start")
    if type(start) is not int or not 0 <= start < len(transcript) or len(transcript) - start > 200:
        return None
    question = transcript[start]
    prompt = question.get("content")
    if question.get("role") != "user" or not isinstance(prompt, str):
        return None
    # User requests to omit a comparison do not make a lookup comparative.
    scope = re.sub(r"\b(?:no|without) (?:any )?comparisons?\b", "", prompt, flags=re.I)
    _, mixed, interpret = grounded_chat.response_requirements(
        state, authorized_sources,
    )
    if mixed or interpret or _COMPLEX_QUESTION.search(scope) or any(symbol in scope for symbol in "$£€¥%"):
        return None
    return scope


def _describe_receipt(toolbox, entry, ref):
    """Check the durable metadata receipt without reading its catalog rows."""
    frame = entry.get("result")
    if not isinstance(frame, str):
        return None
    _, separator, body = frame.partition(">")
    if not separator or not body.endswith("</data>"):
        return None
    try:
        payload = json.loads(body.removesuffix("</data>"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "describe" or not payload.get("id"):
        return None
    source = source_queries._authorized_job(payload["id"], actor=toolbox.actor,
                                             studio=toolbox.studio, session=toolbox.session)
    if (source.kind == source.DESCRIBE and source.state == source.SUCCEEDED
            and source.result_expired_at is None and source.grant_id == ref["context"]["source_id"]
            and source.policy_fingerprint == ref["context"]["policy_revision"]):
        return source
    return None


def _empty_doc_read(toolbox, entry):
    # A blocked or missing read must match the tool's complete error and carry no evidence
    # or other effect. A real file can itself begin with "Error".
    if (entry.get("is_error") is not True or entry.get("provenance") is not None
            or set(entry) - {"role", "name", "tool_use_id", "input", "result", "is_error", "provenance", "ts"}):
        return False
    args = entry.get("input")
    if not isinstance(args, dict) or set(args) != {"path"} or not isinstance(args["path"], str):
        return False
    path = args["path"].strip()
    if (not path or len(path) > 1024 or path.startswith("/") or ".." in path.split("/")
            or any(ord(char) < 32 or char == "\\" for char in path)):
        return False
    result = entry.get("result")
    if path == "metrics.yaml":
        from .metric_context import SHARING_DISABLED

        # This policy check happens before the registry is opened. Do not
        # inspect the file or retry a disabled read to validate the refusal.
        return (getattr(toolbox, "share_report_source", None) is False
                and not toolbox.is_report_bound and result == SHARING_DISABLED)
    try:
        resolved = toolbox._resolve_read_path(path)
        if resolved is None:
            from .tools import unreadable_doc_path

            return (getattr(toolbox, "is_report_bound", None) is False
                    and result == unreadable_doc_path(toolbox, path))
        return result == f"Error: file not found: {path}" and not resolved.exists()
    except (OSError, RuntimeError, ValueError):
        return False


def _turn_tools(transcript, start):
    for entry in transcript[start:]:
        if entry.get("role") != "tool" or entry.get("_internal"):
            continue
        # A parallel metadata call is closed without dispatch while the worker
        # runs its sibling. Keep the closure for provider replay, but never
        # count it as a catalog receipt or a read against another grant.
        if (entry.get("name") == "describe_source" and entry.get("input") == {}
                and entry.get("result") == source_tools.DEFERRED_RESULT and entry.get("is_error") is False
                and set(entry) == {"role", "tool_use_id", "name", "input", "result", "is_error", "ts"}):
            continue
        yield entry


def _schema_sample(entry, observed):
    """Recognize only a bounded, unfiltered sample of the final lookup's own relation."""
    data = entry["provenance"]
    if (entry.get("input", {}).get("present") or not observed["relation"] or observed["total"]
            or observed["date_cell"] != observed["day_column"] or observed["measure_cell"] != observed["label"]
            or observed["clock_projection"] or observed["requires_native_date"]
            or data.get("truncated") is not False or data.get("preview_truncated") is not False
            or not data["rows"] or data.get("rows_returned") != len(data["rows"])
            or not isinstance(data.get("query"), str)):
        return False
    try:
        sample = sqlglot.parse_one(data["query"], read="postgres")
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return False
    if (not isinstance(sample, exp.Select) or sample.expressions != [exp.Star()]
            or any(value for key, value in sample.args.items() if key not in {"expressions", "from_", "limit"})):
        return False
    origin, limit = sample.args.get("from_"), sample.args.get("limit")
    table = origin.this if origin else None
    if (not isinstance(table, exp.Table) or (table.db, table.name) != observed["relation"]
            or any(value for key, value in table.args.items() if key not in {"this", "db"})
            or not isinstance(limit, exp.Limit) or not isinstance(limit.expression, exp.Literal)
            or not limit.expression.is_int or len(limit.expression.this) > 3
            or not len(data["rows"]) <= int(limit.expression.this) <= source_queries.PREVIEW_ROWS
            or any(value for key, value in limit.args.items() if key != "expression")):
        return False
    try:
        day_index = data["columns"].index(observed["day_column"])
        amount_index = data["columns"].index(observed["label"])
    except ValueError:
        return False
    # Never substitute a sample cell or disregard conflicting evidence.
    days = [row[day_index] for row in data["rows"]]
    try:
        if not all(date.fromisoformat(day).isoformat() == day for day in days):
            return False
    except (ValueError, TypeError):
        return False
    matches = [row[amount_index] for row in data["rows"] if row[day_index] == observed["day"].isoformat()]
    return not matches or (len(matches) == 1 and bool(_VALUE.fullmatch(str(matches[0])))
                           and Decimal(str(matches[0])) == observed["value"])


def candidate(toolbox, state):
    session = getattr(toolbox, "session", None)
    if (getattr(session, "purpose", None) != WORKSPACE
            or not getattr(toolbox, "workspace_source_first", False)
            or state.get("_private_results") or state.get("_private_run_pending")):
        return None
    scope = observation_scope(state, getattr(toolbox, "discovered_source_names", ()))
    if scope is None:
        return None
    transcript = state["transcript"]
    start = state["_answer_review"]["start"]
    entries = list(_turn_tools(transcript, start))
    reads = [e for e in entries if e.get("name") in source_presentation.READS]
    if not reads or reads[-1].get("name") != "query_source":
        return None
    entry = reads[-1]
    ref = answer_review.reference(entry)
    if ref is None:
        return None
    request = entry.get("input", {})
    lookup = request.get("day_lookup")
    typed = lookup is not None and "sql" not in request
    # Only the last result may be selected. For raw SQL every prior successful
    # read still disqualifies it unless it is the single schema sample below.
    selection = {"explicit_entry": entry} if typed or len(reads) > 1 else {}
    if (selection and entries[-1] is not entry) or not source_presentation.available(state, **selection):
        return None
    if source_presentation.current_entry(state, **selection) is not entry:
        return None
    prov = entry["provenance"]
    earlier = []
    descriptions = []
    empty_docs = False
    for event in entries:
        name = event.get("name")
        if name == "query_source" and event is not entry:
            if event.get("is_error") is True and not event.get("provenance"):
                continue
            previous = answer_review.reference(event)
            if previous is None:
                return None
            earlier.append((event, previous))
        elif name == "describe_source":
            if event.get("input", {}).get("source_id") != prov["source_id"]:
                return None
            if not event.get("is_error"):
                descriptions.append(event)
        elif name == "read_doc" and _empty_doc_read(toolbox, event):
            empty_docs = True
        elif name not in {"list_data_sources", "query_source"}:
            return None
    if empty_docs and not typed and not descriptions:
        return None
    observed = _simple_read(prov, scope, lookup if typed else None)
    if observed is None:
        return None
    if earlier and not typed:
        if len(earlier) != 1 or not descriptions or not _schema_sample(earlier[0][0], observed):
            return None
        observed["sampled"] = True
    job = source_presentation.recheck(toolbox, ref)
    if job.grant.datasource.type != "vertica":
        return None
    for _, previous in earlier:
        prior_job = source_presentation.recheck(toolbox, previous)
        if not typed:
            payload = source_queries.public_result(prior_job, actor=toolbox.actor, studio=toolbox.studio,
                                                   session=toolbox.session, observe=True)
            sample = source_tools.evidence(prior_job, payload)
            if not sample or answer_review.digest(sample) != previous["evidence_hash"]:
                raise PermissionDenied("This source query result has changed.")
    if typed and any(not _describe_receipt(toolbox, event, ref) for event in descriptions):
        return None
    if (observed["requires_native_date"] or observed.get("sampled") or (empty_docs and not typed)) and not _confirmed_describe(
            toolbox, descriptions, ref, observed):
        return None
    return ref, job, observed



_CATALOG_NUMERIC = re.compile(
    r"(?:int(?:eger|8)?|bigint|smallint|tinyint|float(?:4|8)?|double precision|real|numeric|decimal|number|money)"
    r"(?:\([0-9 ,]+\))?", re.I
)


def _catalog_confirms(receipt, observed):
    # Hydrate only an authorized receipt, and read the result and expiry
    # marker together so a concurrent expiry cannot restore stale metadata.
    try:
        receipt.refresh_from_db(fields=["result", "result_expired_at"])
    except receipt.DoesNotExist:
        return False
    result = receipt.result
    if (receipt.result_expired_at or not isinstance(result, dict) or result.get("truncated") is not False
            or result.get("columns") != ["table_schema", "table_name", "column_name", "data_type", "ordinal_position"]
            or not isinstance(result.get("rows"), list)):
        return False
    found = {}
    for row in result["rows"]:
        if (isinstance(row, list) and len(row) == 5 and tuple(row[:2]) == observed["relation"]
                and row[2] in (observed["day_column"], observed["label"]) and isinstance(row[3], str)):
            if row[2] in found:
                return False
            found[row[2]] = row[3].strip().lower()
    # A measure search can omit the date column. A same-relation sample and
    # the exact returned day can corroborate an unmodified equality lookup.
    # Casts and ranges always need an explicit native DATE in the catalog.
    day_type = found.get(observed["day_column"])
    return ((day_type == "date" or (day_type is None and observed.get("sampled")
                                   and not observed["requires_native_date"]))
            and bool(_CATALOG_NUMERIC.fullmatch(found.get(observed["label"], ""))))


def resumed_candidate(toolbox, state, call_id):
    """Fast finish a typed result or a raw result confirmed by prior catalog rows."""
    start = state["_answer_review"].get("start")
    transcript = state["transcript"]
    if type(start) is not int or not 0 <= start < len(transcript) or len(transcript) - start > 200:
        return None
    entries = list(_turn_tools(transcript, start))
    if not entries or entries[-1].get("tool_use_id") != call_id or entries[-1].get("name") != "query_source":
        return None
    final = entries[-1]
    typed = isinstance(final.get("input", {}).get("day_lookup"), dict)
    descriptions = [e for e in entries[:-1] if e.get("name") == "describe_source" and not e.get("is_error")]
    if not typed and not descriptions:
        return None

    selected = candidate(toolbox, state)
    if selected is None or selected[0]["tool_result_id"] != call_id:
        return None
    if typed:
        return selected
    ref, _, observed = selected
    if observed["requires_native_date"] or observed.get("sampled") or _confirmed_describe(toolbox, descriptions, ref, observed):
        return selected
    return None


def _confirmed_describe(toolbox, descriptions, ref, observed):
    if not observed["relation"]:
        return False
    for entry in reversed(descriptions[-3:]):
        try:
            receipt = _describe_receipt(toolbox, entry, ref)
        except PermissionDenied:
            return False
        if receipt is not None and _catalog_confirms(receipt, observed):
            return True
    return False



def submission(args, state, toolbox):
    selected = candidate(toolbox, state) if args == {"mode": MODE} else None
    if selected is None:
        raise ValueError("Observed mode requires one complete current Vertica query with an observed date and measure. "
                         "Send only mode, or use analysis or clarification.")
    ref, job, observed = selected
    payload = source_queries.public_result(job, actor=toolbox.actor, studio=toolbox.studio, session=toolbox.session)
    prov = source_tools.evidence(job, payload)
    if not prov or answer_review.digest(prov) != ref["evidence_hash"]:
        raise PermissionDenied("This source query result has changed.")
    day = observed["day"]
    words = observed["label"].lower().split("_")
    currency = words.pop().upper() if len(words) > 1 and words[-1] in _CURRENCIES else ""
    if observed["total"] and "total" not in words:
        words.insert(0, "total")
    label = " ".join(words).capitalize()
    measure = format(observed["value"], ",f")
    if "." in measure:
        measure = measure.rstrip("0").rstrip(".")
    if currency:
        whole, _, fractional = measure.partition(".")
        measure = f"{currency} {whole}.{fractional.ljust(2, '0')}"
    show = answer_review.escaped
    day_text = show(day.isoformat()) if day else "the source’s current date"
    text = (f"**{show(label)}** was **{show(measure)}** on {day_text}, from "
            f"{show(prov['source_name'])}. The business definition remains unverified.")
    cells = [{"row": 0, "column": observed["measure_cell"]}]
    checks = {"observed_cells": cells}
    if observed["date_cell"]:
        cells.insert(0, {"row": 0, "column": observed["date_cell"]})
    if observed["clock_projection"] or not observed["date_cell"]:
        checks["observed_date_predicate"] = {
            "column": observed["day_column"],
            "value": "CURRENT_DATE" if observed["clock_projection"] or not day else day.isoformat(),
        }
    return text, [ref], checks
