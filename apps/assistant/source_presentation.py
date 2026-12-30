"""Display the bounded worker result of one authorized SQL read."""
from decimal import Decimal

from django.core.exceptions import PermissionDenied

from . import answer_review, source_queries, source_tools
from .models import SourceQuery

SQL_READS = {"query_source", "compare_source_periods"}
READS = SQL_READS | {"fetch_api_source", "read_tabular_source", "private_analysis_table",
                    "query_metric", "query_report_data"}


def current_entry(state, *, explicit_entry=None):
    transcript = state["transcript"]
    start = state["_answer_review"]["start"]
    if len(transcript) - start > 200:
        return None
    reads = [entry for entry in transcript[start:] if entry.get("role") == "tool" and entry.get("name") in READS]
    if not reads or reads[-1]["name"] not in SQL_READS:
        return None
    latest = reads[-1]
    result = latest.get("provenance") or {}
    source_id = result.get("source_id")
    call_id = latest.get("tool_use_id")
    job_id = result.get("query_id")
    if not source_id or not call_id or not job_id:
        return None
    binding = state["_answer_review"].get("present_source")
    selected = latest is explicit_entry or binding == {"call": call_id, "job": job_id}
    seen_calls = {call_id}
    seen_jobs = {job_id}
    for previous in reads[:-1]:
        previous_call = previous.get("tool_use_id")
        if not previous_call or previous_call in seen_calls:
            return None
        seen_calls.add(previous_call)
        prior = previous.get("provenance")
        # A report lookup redirected to this grant produced no data.
        if (previous["name"] in {"query_report_data", "query_metric"} and previous.get("is_error") is True
                and prior == {"kind": "source_route", "source_id": source_id}
                and state["_answer_review"].get("routed_source_id") == source_id):
            continue
        if previous["name"] not in SQL_READS or previous.get("input", {}).get("source_id") != source_id:
            return None
        if previous.get("is_error") and not prior:
            continue
        if not selected or not answer_review.reference(previous):
            return None
        prior_job = prior.get("query_id")
        if (not prior_job or prior_job in seen_jobs or prior.get("source_id") != source_id
                or prior.get("policy_revision") != result.get("policy_revision")):
            return None
        seen_jobs.add(prior_job)
    return latest


def available(state, *, explicit_entry=None):
    entry = current_entry(state, explicit_entry=explicit_entry)
    return complete_reference(entry) is not None and len(entry["provenance"]["columns"]) <= 16


def complete_reference(entry):
    """Return a reference only when the evidence includes the entire SQL result."""
    ref = answer_review.reference(entry or {})
    if not ref or entry["name"] not in SQL_READS:
        return None
    prov = entry["provenance"]
    if (prov.get("query") and prov.get("source_id") == (entry.get("input") or {}).get("source_id")
            and prov.get("query_id") and prov.get("policy_revision") and prov.get("executed_at")
            and not prov["truncated"] and prov.get("preview_truncated") is False
            and prov.get("rows_returned") == len(prov["rows"])):
        return ref
    return None


def recheck(toolbox, ref):
    ctx = ref["context"]
    job = source_queries._authorized_job(ctx.get("query_id"), actor=toolbox.actor,
                                         studio=toolbox.studio, session=toolbox.session)
    if (job.kind != SourceQuery.QUERY or job.state != SourceQuery.SUCCEEDED or job.result_expired_at
            or job.grant_id != ctx.get("source_id") or job.policy_fingerprint != ctx.get("policy_revision")):
        raise PermissionDenied("This source query result is no longer available.")
    return job


def comparison_table_issue(entry, job, columns, rows):
    from trellum.data.assistant_query import validate_query
    from .source_access import effective_relations
    from .source_periods import COMPARISON_COLUMNS, comparison_sql

    args = entry["input"]
    if (validate_query(comparison_sql(args), effective_relations(job.grant)) != job.sql
            or tuple(columns) != COMPARISON_COLUMNS or len(rows) != 1):
        raise ValueError("The saved query does not match the requested period comparison.")
    previous_start, previous_end, previous, current_start, current_end, current, change, percent = rows[0]
    if current_end is None:
        return "The source has no dated observations for this comparison."
    if any(n is not None and not Decimal(str(n)).is_finite() for n in (previous, current, change, percent)):
        return "The source returned a non-finite value. A change could not be calculated."
    return None


def _period_comparison(entry, job, columns, rows):
    from .source_periods import measure_label
    issue = comparison_table_issue(entry, job, columns, rows)
    if issue:
        return [issue]
    args = entry["input"]
    previous_start, previous_end, previous, current_start, current_end, current, change, percent = rows[0]

    def amount(value):
        if value is None:
            return "No measured total"
        number = Decimal(str(value))
        rendered = format(number, ",f") if abs(number.adjusted()) < 128 else str(number)
        return answer_review.escaped(rendered)

    measure = answer_review.escaped(measure_label(args["value_column"]))
    if change is None:
        headline = "A change could not be calculated because a period has no measured total."
    else:
        delta = Decimal(str(change))
        headline = f"{measure} was unchanged."
        if delta:
            direction = "increased" if delta > 0 else "decreased"
            percentage = "" if percent is None else f" ({amount(Decimal(str(percent)).copy_abs())}%)"
            headline = f"{measure} {direction} by {amount(delta.copy_abs())}{percentage}."
    return [headline, "", f"| Period | From | Through | {measure} |", "| --- | --- | --- | --- |",
            f"| Current | {current_start} | {current_end} | {amount(current)} |",
            f"| Previous | {previous_start} | {previous_end} | {amount(previous)} |"]


def submission(args, state, toolbox):
    # A model may repeat the displayed cells or write a caption. Only the
    # authorized worker payload is rendered. Scope and selection remain binding.
    if (len(answer_review.encoded(args).encode()) > answer_review.MAX_BYTES
            or set(args) - {"mode", "tool_result_id", "columns", "text", "rows"} or not available(state)):
        raise ValueError("Use one complete SQL query result with at most sixteen columns.")
    entry = current_entry(state)
    ref = answer_review.reference(entry)
    if args.get("tool_result_id", ref["tool_result_id"]) != ref["tool_result_id"]:
        raise ValueError("Use the completed SQL query from this question.")
    if "columns" in args and args["columns"] != entry["provenance"]["columns"]:
        raise ValueError("Use the returned SQL columns in their original order, or omit columns.")
    job = recheck(toolbox, ref)
    payload = source_queries.public_result(job, actor=toolbox.actor, studio=toolbox.studio, session=toolbox.session)
    prov = source_tools.evidence(job, payload)
    if not prov or answer_review.digest(prov) != ref["evidence_hash"]:
        raise PermissionDenied("This source query result has changed.")
    columns, rows = prov["columns"], prov["rows"]
    lines = []
    if entry["name"] == "compare_source_periods":
        lines = _period_comparison(entry, job, columns, rows)
    elif rows:
        def line(values):
            return "| " + " | ".join(answer_review.escaped(cell) for cell in values) + " |"
        lines.extend([line(columns), "| " + " | ".join("---" for _ in columns) + " |"])
        lines.extend(line(row) for row in rows)
    else:
        lines.append("The executed query returned no rows.")
    if entry["name"] == "compare_source_periods":
        show = answer_review.escaped
        lines.append(f"\nCalculated from {show(prov['source_name'])} by summing {show(entry['input']['value_column'])} "
                     f"in {show(entry['input']['relation'])} across all records in each date range.")
    else:
        lines.append("\n" + answer_review.source_summary(ref["context"]))
    text = "\n".join(lines)
    if len(text.encode()) > answer_review.MAX_BYTES:
        raise ValueError("The SQL result exceeds the display budget. Narrow the query.")
    return text, [ref], {"_charts": []}
