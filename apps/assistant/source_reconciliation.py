"""Reconcile two independent authorized result sets locally on exact keys."""
from datetime import date
from decimal import Decimal, localcontext
import json
import re

import sqlglot
from sqlglot import exp
from django.core.exceptions import PermissionDenied

from . import answer_review, source_queries, source_tools
from .models import SourceQuery

INPUT = {
    "type": "object", "additionalProperties": False,
    "properties": {k: {"type": "string"} for k in ("key", "value", "period_start", "period_end")},
    "required": ["key", "value", "period_start", "period_end"],
}
SUBMISSION_INSTRUCTION = (
    "For reconcile, send only mode, actual and target. Map key, value, period_start and period_end "
    "to exact returned column names (actual=SQL, target=tabular). Optional text is ignored. "
    "Omit tool_result_id, context, and all other fields."
)
INSTRUCTION = (
    "For an actual-versus-target comparison across PostgreSQL and a spreadsheet, read each independently. "
    "Do not copy target amounts or key lists into SQL. Use both complete returned sets without LIMIT/OFFSET. "
    "Read the file's keys, values and dates; query the same additive measure and unit with its source name, "
    "with one row per key, matching date boundaries as columns, and present=false. Omit totals rows. "
    "After both reads, call submit_answer alone. Trellum binds both reads and calculates the comparison locally. "
    + SUBMISSION_INSTRUCTION
)


def pair(state):
    transcript = state["transcript"]
    start = state["_answer_review"]["start"]
    if len(transcript) - start > 200:
        return None
    latest = {}
    seen = set()
    for entry in transcript[start:]:
        name = entry.get("name")
        if entry.get("role") != "tool" or name not in answer_review._DATA_READS:
            continue
        if name not in {"query_source", "read_tabular_source"}:
            return None
        call = entry.get("tool_use_id")
        if not call or call in seen:
            return None
        seen.add(call)
        latest[entry.get("input", {}).get("source_id")] = entry
    if len(latest) != 2 or {e["name"] for e in latest.values()} != {"query_source", "read_tabular_source"}:
        return None
    result = {}
    for source_id, entry in latest.items():
        ref = answer_review.reference(entry)
        prov = entry.get("provenance") or {}
        if (not ref or prov.get("source_id") != source_id or not prov.get("policy_revision")
                or prov.get("truncated") is not False or prov.get("preview_truncated") is not False
                or not prov["rows"] or prov.get("rows_returned") != len(prov["rows"])):
            return None
        result["actual" if entry["name"] == "query_source" else "target"] = entry
    return result


def _values(prov, fields):
    if (not isinstance(fields, dict) or set(fields) != set(INPUT["required"])
            or any(not isinstance(col, str) or col not in prov["columns"] for col in fields.values())
            or len(set(fields.values())) != 4):
        raise ValueError("Select distinct key, value, period_start and period_end columns from each result.")
    indices = [prov["columns"].index(fields[k]) for k in INPUT["required"]]
    result = {}
    dates = set()
    for row in prov["rows"]:
        key, value, start, end = [row[i] for i in indices]
        if (type(key) not in (str, int) or (isinstance(key, str) and not key.strip()) or key in result
                or type(value) not in (int, float, str) or not re.fullmatch(r"-?\d{1,32}(?:\.\d{1,16})?", str(value))):
            raise ValueError("Each side needs unique nonempty keys and one bounded numeric value per key.")
        try:
            if date.fromisoformat(start).isoformat() != start or date.fromisoformat(end).isoformat() != end or start > end:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("Each side must supply a valid ISO date range.") from None
        result[key] = Decimal(str(value))
        dates.add((start, end))
    return result, dates


def _measure(column):
    tokens = re.findall(r"[a-z0-9]+", column.casefold())
    units = set(tokens) & {"usd", "eur", "gbp", "cad", "aud", "nzd", "jpy", "chf", "inr", "cny", "units", "orders"}
    if len(units) != 1 or set(tokens) & {"avg", "average", "rate", "percent", "pct", "per", "ratio"}:
        raise ValueError("Both measure columns must identify the same additive measure and unit.")
    measure = [t for t in tokens if t not in {"actual", "actuals", "target", "targets", "budget", "total"} | units]
    if not measure and not units <= {"orders", "units"}:
        raise ValueError("Both currency columns must identify the measure as well as the currency.")
    return units, measure


def _check_scope(job):
    if job.kind == SourceQuery.TABULAR:
        spec = json.loads(job.sql)
        if spec.get("offset", 0) or spec.get("limit", source_queries.MAX_QUERY_ROWS) < source_queries.MAX_QUERY_ROWS:
            raise ValueError("Read the entire selected spreadsheet without a row limit or offset.")
    else:
        query = sqlglot.parse_one(job.sql, read="postgres")
        if query.find(exp.Limit, exp.Offset, exp.Fetch):
            raise ValueError("Read the selected SQL population without LIMIT or OFFSET.")


def _authorized(toolbox, entry):
    ref = answer_review.reference(entry)
    job = source_queries._authorized_job(ref["context"]["query_id"], studio=toolbox.studio,
                                         actor=toolbox.actor, session=toolbox.session)
    if (job.kind != (SourceQuery.QUERY if entry["name"] == "query_source" else SourceQuery.TABULAR)
            or job.state != SourceQuery.SUCCEEDED or job.result_expired_at
            or job.grant_id != ref["context"]["source_id"] or job.policy_fingerprint != ref["context"]["policy_revision"]):
        raise PermissionDenied("Source query identity changed.")
    return job


def recheck(toolbox):
    sides = pair(toolbox.session.state)
    if not sides:
        raise PermissionDenied("Both reconciliation inputs are required.")
    for entry in sides.values():
        _authorized(toolbox, entry)


def submission(args, state, toolbox):
    sides = pair(state)
    if not sides:
        raise ValueError("Read one complete SQL result and one complete tabular result with matching keys and dates.")
    if not {"mode", "actual", "target"} <= args.keys() <= {"mode", "actual", "target", "text"}:
        raise ValueError("Reuse the two available results. " + SUBMISSION_INSTRUCTION)
    values = {}
    periods = set()
    refs, titles = [], []
    for side in ("actual", "target"):
        entry = sides[side]
        ref = answer_review.reference(entry)
        job = _authorized(toolbox, entry)
        _check_scope(job)
        payload = source_queries.public_result(job, studio=toolbox.studio, actor=toolbox.actor, session=toolbox.session)
        prov = source_tools.evidence(job, payload)
        if not prov or answer_review.digest(prov) != ref["evidence_hash"]:
            raise PermissionDenied("Source result changed.")
        values[side], dates = _values(prov, args[side])
        periods.update(dates)
        refs.append(ref)
        titles.append(answer_review.escaped(prov["source_name"]))
    actual, target = values["actual"], values["target"]
    actual_fields, target_fields = args["actual"], args["target"]
    units, measure = _measure(actual_fields["value"])
    if (actual_fields["key"].casefold() != target_fields["key"].casefold()
            or (units, measure) != _measure(target_fields["value"])):
        raise ValueError("Select corresponding key columns and the same additive measure in the same unit.")
    if len(periods) != 1 or actual.keys() != target.keys():
        raise ValueError("The periods or keys differ. Inspect the missing keys and align the result sets before totaling.")
    start, end = periods.pop()
    key_title = answer_review.escaped(actual_fields["key"])
    actual_title = answer_review.escaped(actual_fields["value"])
    target_title = answer_review.escaped(target_fields["value"])
    unit = next(iter(units))
    if unit not in {"orders", "units"}:
        unit = unit.upper()
    lines = [f"| {key_title} | Actual · {actual_title} | Target · {target_title} | Actual minus target |",
             "| --- | ---: | ---: | ---: |"]
    with localcontext() as ctx:
        ctx.prec = 64
        gaps = {key: actual[key] - target[key] for key in actual}
        for key in actual:
            a, b = actual[key], target[key]
            lines.append(f"| {answer_review.escaped(key)} | {a:,f} | {b:,f} | {gaps[key]:,f} |")
        a, b = sum(actual.values()), sum(target.values())
        lines.append(f"| **Total** | **{a:,f}** | **{b:,f}** | **{a-b:,f}** |")
        gap = a - b
        overall = ("Actuals matched the total target." if gap == 0 else
                   f"Actuals were {abs(gap):,f} {unit} {'above' if gap > 0 else 'below'} the total target.")
        lowest = min(gaps.values())
        if lowest < 0:
            tied = [key for key, value in gaps.items() if value == lowest]
            names = ", ".join(answer_review.escaped(key) for key in tied[:3])
            if len(tied) > 3:
                names += f" and {len(tied) - 3} others"
            detail = f"The largest shortfall was {abs(lowest):,f} {unit} ({names})."
        else:
            detail = "Every returned key met or exceeded its target."
    lines = [f"For {start} through {end}, the {len(actual)} returned keys match.",
             f"{overall} {detail}", "", *lines]
    lines += ["", f"Actuals from {titles[0]} and targets from {titles[1]}. Totals cover the returned rows "
              "using the reported key, measure and period labels."]
    text = "\n".join(lines)
    if len(text.encode()) > answer_review.MAX_BYTES:
        raise ValueError("The reconciliation exceeds the display bound. Narrow the source reads.")
    return text, refs, {}
