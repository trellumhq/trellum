"""Private report inputs from an exact reviewed query. No cell values in saved source."""
import json
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import PermissionDenied

from . import answer_review, authoring_access, work
from .context_refs import _report_revision

NAME = "save_private_table_report"
ROOT = "reports/query-result/"
INPUT = ROOT + "result_input.py"
MARKER = "# Trellum private table input: "
SOURCE = """import pandas as pd
from trellum import BaseReport
from trellum.components import DataTable

from .result_input import load_snapshot


class QueryResult(BaseReport):
    def generate(self, ctx):
        snapshot = load_snapshot()
        frame = pd.DataFrame(**snapshot["table"], dtype=object)
        ctx.set_header(subtitle=snapshot["source"])
        ctx.add_section("Result", [DataTable(frame, "Query result", static=True)])
"""
MANIFEST = "slug: query-result\nname: Query result\ndescription: A private snapshot of the returned report query rows.\n"


def enabled(toolbox):
    flag = getattr(toolbox, "grounded_chat_enabled", None)
    if flag is not None:
        return flag
    return str(toolbox.studio.org_id) in settings.TRELLUM_GROUNDED_CHAT_ORGS


def pin_turn(toolbox, *, continuing):
    if continuing:
        toolbox.grounded_chat_enabled = (toolbox.session.state.get("_answer_review") or {}).get("grounded_chat") is True
    else:
        toolbox.grounded_chat_enabled = str(toolbox.studio.org_id) in settings.TRELLUM_GROUNDED_CHAT_ORGS


def report_version(studio, slug):
    from apps.reports.models import Report
    report = Report.objects.filter(studio=studio, slug=slug, present_in_scan=True,
        data_expired_at__isnull=True).only("slug", "first_seen_at", "last_built_at", "data_expired_at").first()
    if report:
        return {"id": report.pk, "version": _report_revision(report)}


def snapshot_pin(recipe):
    return {"id": f"table:{recipe['report']['id']}:{work.digest(recipe)[:32]}",
            "policy": recipe["report"]["version"]}


def private_only(revision):
    if any(p["id"].startswith("table:") for p in revision.provenance):
        raise work.WorkError("This report uses a private chat snapshot and cannot be published.")


def _entry(transcript, recipe):
    idx = recipe["entry"]
    if type(idx) is not int or not 0 <= idx < len(transcript):
        raise work.WorkError("The original result is no longer available. Query the report again.")
    entry = transcript[idx]
    ref = answer_review.reference(entry)
    if not ref or ref["tool_result_id"] != recipe["tool_result_id"] or ref["evidence_hash"] != recipe["evidence_hash"]:
        raise work.WorkError("The original result is no longer available. Query the report again.")
    return entry["provenance"]


def _result_files(recipe):
    key = uuid.UUID(work.digest(recipe)[:32])
    loader = (MARKER + answer_review.encoded(recipe) + "\n"
        "import json\nimport os\nfrom pathlib import Path\n\n\n"
        "def load_snapshot():\n"
        f'    path = Path(os.environ["TRELLUM_SNAPSHOTS_DIR"]) / "{key}.json"\n'
        '    return json.loads(path.read_text(encoding="utf-8"))\n')
    return {"path": INPUT, "content": loader}


def _check_regroup(original, updated):
    scopes = []
    for entry in (original, updated):
        declared = answer_review.query_context("query_report_data", entry.get("input"))
        actual = entry["provenance"]
        if not declared or any(key not in actual or answer_review.encoded(actual[key]) != answer_review.encoded(value)
                               for key, value in declared.items()):
            raise work.WorkError("The declared query must match the executed report scope.")
        scopes.append({key: value for key, value in declared.items() if key != "group_by"})
        if (actual.get("truncated") is not False or type(actual.get("rows_after")) is not int
                or actual.get("rows_grouped") != actual["rows_after"]
                or actual.get("rows_returned") != len(actual["rows"])):
            raise work.WorkError("A regrouping requires complete results including every grouping key.")
    before, after = original["provenance"], updated["provenance"]
    if scopes[0] != scopes[1] or before["rows_after"] != after["rows_after"]:
        raise work.WorkError("Preserve the original report, dataset, filters, dates and aggregations.")
    additive = [(m["column"], m["agg"]) for m in before["aggregate"] if m["agg"] in {"sum", "count"}]
    if not before["aggregate"] and before["group_by"] and after["group_by"]:
        additive.append(("row_count", "count"))
    for column, operation in additive:
        totals = []
        has_float = False
        for result in (before, after):
            if not result["rows"]:
                totals.append(None)
                continue
            index = result["columns"].index(column)
            values = [row[index] for row in result["rows"] if row[index] is not None]
            if any(type(value) not in (int, float) for value in values):
                raise work.WorkError("The regrouped additive measure must be numeric.")
            has_float |= any(isinstance(value, float) for value in values)
            totals.append(sum(Decimal(str(value)) for value in values) if values else None)
        left, right = totals
        if left == right:
            continue
        if (left is None or right is None or operation == "count" or not has_float
                or abs(left - right) > max(abs(left), abs(right)) * Decimal("1e-14")):
            raise work.WorkError("The regrouped totals do not reconcile with the original result.")


def prepare(toolbox, args, context):
    """Only accepted projections, or a fresh regrouping of the same draft's report."""
    if not enabled(toolbox):
        raise PermissionDenied("Private table reports are unavailable.")
    edit = "work_id" in args
    if edit != ("expected_revision" in args):
        raise work.WorkError("Provide both the work and expected revision for an edit.")
    entries = toolbox.session.state["transcript"]
    identity = {k: args[k] for k in ("tool_result_id", "evidence_hash")}
    table = next((e for e in reversed(entries[-200:]) if e.get("role") == "assistant"
                  and e.get("_answer_evidence")), {})
    columns = table.get("_answer_table_columns") if table.get("_answer_evidence") == [identity] else None
    start = max(0, len(entries) - 200)
    if columns is None:
        if not edit:
            raise work.WorkError("Select the latest accepted table answer.")
        start = max(start, toolbox.session.state.get("_answer_review", {}).get("start", len(entries)))
        latest_read = next((e for e in reversed(entries[start:]) if e.get("role") == "tool"
                            and e.get("name") == "query_report_data"), {})
        latest_ref = answer_review.reference(latest_read)
        if not latest_ref or any(latest_ref[k] != v for k, v in identity.items()):
            raise work.WorkError("Select the latest successful report query from this question.")
    # IDs may repeat across provider rounds. Bind the execution and its cells.
    idx = next((i for i in range(len(entries) - 1, start - 1, -1) if entries[i].get("role") == "tool"
                and entries[i].get("name") == "query_report_data" and entries[i].get("tool_use_id") == args["tool_result_id"]
                and (answer_review.reference(entries[i]) or {}).get("evidence_hash") == args["evidence_hash"]), None)
    if idx is None:
        raise work.WorkError("Use an exact authorized report-query result.")
    prov = entries[idx]["provenance"]
    version = prov.get("private_report_version")
    if not version or version != report_version(toolbox.studio, prov["report"]):
        raise work.WorkError("The source report changed. Query it again.")
    columns = prov["columns"] if columns is None else columns
    if (not 1 <= len(columns) <= 16 or len(set(columns)) != len(columns)
            or not set(columns) <= set(prov["columns"])):
        raise work.WorkError("A private table report requires up to sixteen returned columns.")
    recipe = {**identity, "entry": idx, "columns": columns, "report": version}
    if len(answer_review.encoded(recipe)) > 8192:
        raise work.WorkError("The snapshot descriptor is too large; narrow the table columns.")
    pin = snapshot_pin(recipe)
    authoring_access.authorize([pin], **context)
    if edit:
        files = work.read_revision(args["work_id"], args["expected_revision"], **context)["files"]
        prior = next((f for f in files if f["path"] == INPUT), None)
        if prior is None or not prior["content"].startswith(MARKER):
            raise work.WorkError("Select a draft created from a private table answer.")
        old_recipe = parse_recipe(prior["content"])
        _entry(entries, old_recipe)
        if old_recipe["report"] != version:
            raise work.WorkError("Edit the draft using its original report.")
        if old_recipe != recipe:
            _check_regroup(entries[old_recipe["entry"]], entries[idx])
        files = [_result_files(recipe) if f["path"] == INPUT else f for f in files]
    else:
        files = [{"path": ROOT + "report.yaml", "content": MANIFEST},
                 {"path": ROOT + "generator.py", "content": SOURCE}, _result_files(recipe)]
    return files, pin


def parse_recipe(content):
    try:
        header = content.partition("\n")[0]
        if len(header) > 8192 + len(MARKER) or not header.startswith(MARKER):
            raise ValueError
        recipe = json.loads(header[len(MARKER):])
        if not isinstance(recipe, dict) or set(recipe) != {"entry", "report", "columns", "tool_result_id", "evidence_hash"}:
            raise ValueError
        report = recipe["report"]
        if not isinstance(report, dict) or set(report) != {"id", "version"} or type(report["id"]) is not int:
            raise ValueError
        return recipe
    except (TypeError, ValueError, RecursionError):
        raise work.WorkError("The private table input changed. Restore it from the original answer.") from None


def mount(source, pins, conversation):
    item = next((f for f in source if f["path"] == INPUT and f["content"].startswith(MARKER)), None)
    if item is None:
        return None
    recipe = parse_recipe(item["content"])
    if snapshot_pin(recipe) not in pins:
        raise PermissionDenied("This revision has no access to the selected result.")
    prov = _entry(conversation.transcript, recipe)
    positions = [prov["columns"].index(c) for c in recipe["columns"]]
    table = {"columns": recipe["columns"], "data": [[row[i] for i in positions] for row in prov["rows"]]}
    if any(isinstance(v, (list, dict)) for row in table["data"] for v in row):
        raise work.WorkError("Select scalar value columns for the private report.")
    data = {"table": table, "source": answer_review.source_summary(prov, format_value=str)}
    return f"snapshots/{uuid.UUID(work.digest(recipe)[:32])}.json", answer_review.encoded(data).encode()
