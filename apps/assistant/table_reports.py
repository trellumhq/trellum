"""Private report inputs from reviewed results and built datasets."""
import json
import re
import uuid
from decimal import Decimal
from pathlib import PurePosixPath

from django.conf import settings
from django.core.exceptions import PermissionDenied

from . import answer_review, authoring_access, work
from .context_refs import _report_revision

NAME = "save_private_table_report"
ROOT = "reports/query-result/"
INPUT = ROOT + "result_input.py"
MARKER = "# Trellum private table input: "
SQL_MARKER = "# Trellum private PostgreSQL table input: "
DATASET_MARKER = "# Trellum private report dataset input: "
DATASET_INPUT = "report_input.py"
MAX_DATASET_BYTES = 2 * 1024 * 1024
MAX_DATASET_ROWS = 20_000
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


def dataset_available(toolbox):
    return enabled(toolbox) and not getattr(toolbox, "workspace_source_first", False)


def bind_dataset(toolbox, selection, files, context, *, previous=None):
    """Save a metadata-only binding to the same report build the actor can read."""
    if not dataset_available(toolbox):
        raise PermissionDenied("Built report inputs require a report-backed workspace turn.")
    if type(selection) is not dict or set(selection) != {"slug", "dataset_id", "columns"}:
        raise work.WorkError("Select a built report, dataset, and its required columns.")
    slug, dataset_id, columns = (selection[k] for k in ("slug", "dataset_id", "columns"))
    if (type(slug) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", slug)
            or type(dataset_id) is not str or not 1 <= len(dataset_id) <= 200
            or type(columns) is not list or not 1 <= len(columns) <= 16
            or any(type(c) is not str or not 1 <= len(c) <= 200 for c in columns)
            or len(set(columns)) != len(columns)):
        raise work.WorkError("Select up to sixteen named columns from one built report dataset.")
    if previous is not None:
        authoring_access.authorize(previous.provenance, **context)
        previous_files = previous.content
        old_input, original = _dataset_input(previous_files)
        if original is None:
            raise work.WorkError("This draft has no built report dataset to expand.")
        if snapshot_pin(original) not in previous.provenance:
            raise PermissionDenied("This revision has no access to the selected report dataset.")
        if slug != original["slug"] or dataset_id != original["dataset_id"]:
            raise work.WorkError("Expand the draft's original report and dataset.")
        if not set(original["columns"]) <= set(columns):
            raise work.WorkError("Keep the original dataset columns for existing charts and filters.")
        # Preserve omitted package files and replace only the original server-owned loader.
        by_path = {f["path"]: f for f in previous_files}
        by_path.update((f["path"], f) for f in files)
        if by_path.pop(old_input["path"]) != old_input:
            raise work.WorkError("Omit the generated report_input.py or leave it unchanged.")
        files = list(by_path.values())
    paths = {PurePosixPath(f["path"]) for f in files}
    generators = [p for p in paths if p.name == "generator.py"]
    if (work.source_kind(files) != "report" or len(generators) != 1
            or generators[0].with_name("report.yaml") not in paths
            or any(p.name == DATASET_INPUT for p in paths)):
        raise work.WorkError("Provide one private report with generator.py and report.yaml. The server provides report_input.py.")
    version = report_version(context["studio"], slug)
    if not version:
        raise work.WorkError("The source report output is unavailable.")
    if previous is not None:
        if original["report"] != version:
            raise work.WorkError("The source report changed. Its original build is required to expand this draft.")
        if str(generators[0].with_name(DATASET_INPUT)) != old_input["path"]:
            raise work.WorkError("Keep the draft's original report package.")
        columns = original["columns"] + [column for column in columns if column not in original["columns"]]
    recipe = {**selection, "columns": columns, "report": version}
    pin = snapshot_pin(recipe)
    authoring_access.authorize([pin], **context)
    files = [*files, _dataset_loader(str(generators[0].with_name(DATASET_INPUT)), recipe)]
    return work.validate_files(files)[0], pin


def _dataset_loader(path, recipe):
    key = uuid.UUID(work.digest(recipe)[:32])
    loader = (DATASET_MARKER + answer_review.encoded(recipe) + "\n"
              "import json\nimport os\nfrom pathlib import Path\n\n\n"
              "def load_snapshot():\n"
              f'    path = Path(os.environ["TRELLUM_SNAPSHOTS_DIR"]) / "{key}.json"\n'
              '    return json.loads(path.read_text(encoding="utf-8"))\n')
    return {"path": path, "content": loader}


def _dataset_input(source):
    items = [f for f in source if PurePosixPath(f["path"]).name == DATASET_INPUT
             and f["content"].startswith(DATASET_MARKER)]
    if not items:
        return None, None
    try:
        header = items[0]["content"].partition("\n")[0]
        if len(items) != 1 or len(header) > 24_000:
            raise ValueError
        recipe = json.loads(header[len(DATASET_MARKER):])
        if (type(recipe) is not dict or set(recipe) != {"slug", "dataset_id", "columns", "report"}
                or not all(type(recipe[key]) is str for key in ("slug", "dataset_id"))
                or type(recipe["columns"]) is not list
                or not all(type(column) is str for column in recipe["columns"])):
            raise ValueError
        snapshot_pin(recipe)
    except (TypeError, ValueError, KeyError, RecursionError):
        raise work.WorkError("Restore the server-generated report input from the original draft.") from None
    return items[0], recipe


def preserve_dataset_input(previous, files, context):
    if not any(pin["id"].startswith("table:") for pin in previous.provenance):
        return files
    authoring_access.authorize(previous.provenance, **context)
    loader, recipe = _dataset_input(previous.content)
    if loader is None:
        return files
    path = PurePosixPath(loader["path"])
    paths = {PurePosixPath(item["path"]) for item in files}
    if ({p for p in paths if p.name == "generator.py"} != {path.with_name("generator.py")}
            or path.with_name("report.yaml") not in paths
            or any(not p.is_relative_to(path.parent) for p in paths)):
        raise work.WorkError("Keep the draft's original report package.")
    if snapshot_pin(recipe) not in previous.provenance or loader != _dataset_loader(str(path), recipe):
        raise work.WorkError("Restore the server-generated report input from the original draft.")
    if any(item != loader for item in files if PurePosixPath(item["path"]).name == DATASET_INPUT):
        raise work.WorkError("Omit the generated report_input.py or leave it unchanged.")
    if path in paths:
        return files
    return work.validate_files([*files, loader])[0]


def _project_dataset(payload, columns):
    names, rows = payload["_cols"], payload["_data"]
    dictionaries = payload.get("_dict") or {}
    if type(names) is not list or type(rows) is not list or type(dictionaries) is not dict:
        raise ValueError
    if len(rows) > MAX_DATASET_ROWS:
        raise work.WorkError("The built report dataset exceeds the private input row limit.")
    positions = {name: index for index, name in enumerate(names)}
    if len(positions) != len(names):
        raise work.WorkError("Select a built dataset with unique column names.")
    missing = [column for column in columns if column not in positions]
    if missing:
        raise work.WorkError("Columns unavailable in the built report dataset: " + answer_review.encoded(missing))
    projection = [(positions[column], dictionaries.get(column)) for column in columns]
    if any(vocab is not None and type(vocab) is not list for _, vocab in projection):
        raise ValueError

    blob = bytearray()

    def append(token):
        if len(blob) + len(token) > MAX_DATASET_BYTES:
            raise work.WorkError("The selected columns exceed the private snapshot size limit.")
        blob.extend(token.encode("ascii"))

    append('{"columns":' + answer_review.encoded(columns) + ',"rows":[')
    for row_index, row in enumerate(rows):
        if type(row) is not list or len(row) != len(names):
            raise ValueError
        append(",[" if row_index else "[")
        for column_index, (position, vocab) in enumerate(projection):
            value = row[position]
            if vocab is not None and value is not None:
                if type(value) is not int or not 0 <= value < len(vocab):
                    raise ValueError
                value = vocab[value]
            if type(value) not in (str, int, float, bool, type(None)):
                raise work.WorkError("Select scalar value columns for the private report.")
            if column_index:
                append(",")
            if type(value) is str and len(value) > 4096:
                # Bound the temporary JSON escapes even for a single large value.
                append('"')
                for start in range(0, len(value), 4096):
                    append(answer_review.encoded(value[start:start + 4096])[1:-1])
                append('"')
            else:
                append(answer_review.encoded(value))
        append("]")
    append("]}")
    return bytes(blob)


def mount_dataset(source, pins, *, studio, actor, session):
    """Resolve the pinned projection using the authorized, complete served artifact."""
    _, recipe = _dataset_input(source)
    if recipe is None:
        return None
    pin = snapshot_pin(recipe)
    if pin not in pins:
        raise PermissionDenied("This revision has no access to the selected report dataset.")
    context = dict(studio=studio, actor=actor, session=session)
    authoring_access.authorize([pin], **context)
    from apps.core import storage
    from apps.reports.quarantine import deny
    slug = recipe["slug"]
    deny(studio, slug)
    build = storage.summary_build_identity(studio, slug)
    try:
        raw = storage.read_summary_artifact(studio, slug, "data.json", build=build,
                                            max_bytes=MAX_DATASET_BYTES, scope=True)
    except (OSError, ValueError):
        raise work.WorkError("The built report snapshot is unavailable or exceeds the 2 MiB input limit.") from None
    try:
        data = json.loads(raw)
        if recipe["dataset_id"] in data.get("_chunk_manifests", {}):
            raise work.WorkError("This report dataset is chunked. A private snapshot requires the complete dataset in data.json.")
        blob = _project_dataset(data["_ds_" + recipe["dataset_id"]], recipe["columns"])
        # Presentation is pinned to the very same served artifact and grant as
        # the rows. The isolated renderer still validates the emitted document.
        presentation = answer_review.encoded({
            key: data["_" + key] for key in ("events", "metrics") if "_" + key in data
        }).encode()
    except work.WorkError:
        raise
    except (KeyError, AttributeError, ValueError, TypeError, RecursionError, IndexError):
        raise work.WorkError("The selected dataset or columns are unavailable in the built report's data.json.") from None
    if len(presentation) > 64 * 1024:
        raise work.WorkError("The built report presentation exceeds the private snapshot size limit.")
    if build != storage.summary_build_identity(studio, slug):
        raise work.WorkError("The source report changed while reading it. Open its latest build.")
    deny(studio, slug)
    authoring_access.authorize([pin], **context)
    return f"snapshots/{uuid.UUID(work.digest(recipe)[:32])}.json", blob, presentation


def private_only(revision):
    from .authoring_models import PrivateInvocation
    # SQL snapshots use ordinary source grants. Keep the report's private
    # origin even when a later source edit replaces its generated loader.
    if (any(p["id"].startswith("table:") for p in revision.provenance)
            or PrivateInvocation.objects.filter(session_id=revision.work.session_id, tool=NAME,
                expected_revision__isnull=True, result__work_id=str(revision.work_id)).exists()):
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


def _sql_report(toolbox, args, context, entry, columns):
    from . import source_presentation, source_queries, source_tools

    ref = answer_review.reference(entry)
    job = source_presentation.recheck(toolbox, ref)
    payload = source_queries.public_result(job, actor=toolbox.actor, studio=toolbox.studio, session=toolbox.session)
    prov = source_tools.evidence(job, payload)
    if (not prov or answer_review.digest(prov) != ref["evidence_hash"] or columns != prov["columns"]
            or not 1 <= len(columns) <= 16 or prov["truncated"] or prov["preview_truncated"]
            or prov["rows_returned"] != len(prov["rows"])):
        raise work.WorkError("Select the complete, unchanged SQL table answer.")
    key = str(job.pk)
    loader = (SQL_MARKER + key + "\n"
              "import json\nimport os\nfrom pathlib import Path\n\n\n"
              "def load_snapshot():\n"
              f'    path = Path(os.environ["TRELLUM_SNAPSHOTS_DIR"]) / "{key}.json"\n'
              '    result = json.loads(path.read_text(encoding="utf-8"))\n')
    if entry["name"] == "compare_source_periods":
        from .source_periods import measure_label
        try:
            issue = source_presentation.comparison_table_issue(entry, job, columns, prov["rows"])
        except (TypeError, ValueError, ArithmeticError):
            raise work.WorkError("Select the original accepted period comparison.") from None
        if issue:
            raise work.WorkError("The accepted comparison has no measured table to save.")
        title = measure_label(entry["input"]["value_column"])
        loader += (
            f'    measure = {title!r}\n'
            '    ps, pe, previous, cs, ce, current, change, percent = result["rows"][0]\n'
            '    rows = [["Current", cs, ce, current], ["Previous", ps, pe, previous]]\n'
            '    summary = "A change could not be calculated because a period has no measured total."\n'
            '    if change is not None:\n'
            '        summary = f"{measure} change: {change}" + (f" ({percent}%)" if percent is not None else "")\n'
            '    return {"table": {"columns": ["Period", "From", "Through", measure], "data": rows},\n'
            '            "source": summary + " · Exploratory PostgreSQL result, executed at " + result["executed_at"]}\n'
        )
    else:
        loader += (
            '    return {"table": {"columns": result["columns"], "data": result["rows"]},\n'
            '            "source": "Exploratory PostgreSQL result, executed at " + result["executed_at"]}\n'
        )
    if job.grant.datasource.type != "postgres":
        loader = loader.replace("Exploratory PostgreSQL result", "Exploratory SQL result")
    if "work_id" in args:
        files = work.read_revision(args["work_id"], args["expected_revision"], **context)["files"]
        if not any(f["path"] == INPUT and f["content"] == loader for f in files):
            raise work.WorkError("Edit the draft using its original query snapshot.")
    else:
        files = [{"path": ROOT + "report.yaml", "content": MANIFEST},
                 {"path": ROOT + "generator.py", "content": SOURCE}, {"path": INPUT, "content": loader}]
    return files, None, [key]


def prepare(toolbox, args, context):
    """Only accepted projections, or a fresh regrouping of the same draft's report."""
    if not enabled(toolbox):
        raise PermissionDenied("Private table reports are unavailable.")
    if args.keys() - {"tool_result_id", "evidence_hash", "work_id", "expected_revision"}:
        raise work.WorkError("Select only the accepted table as the report input.")
    edit = "work_id" in args
    if edit != ("expected_revision" in args):
        raise work.WorkError("Provide both the work and expected revision for an edit.")
    entries = toolbox.session.state["transcript"]
    start = max(0, len(entries) - 200)
    table_idx = answer_review.accepted_answer_index(entries, getattr(toolbox, "reply_target", None))
    table = entries[table_idx] if table_idx is not None else {}
    accepted = table.get("_answer_evidence", [])
    identity = {k: args[k] for k in ("tool_result_id", "evidence_hash") if k in args}
    if not identity and not edit and len(accepted) == 1:
        identity = accepted[0]
    if set(identity) != {"tool_result_id", "evidence_hash"}:
        raise work.WorkError("Select the latest accepted table answer with both result identifiers or omit both for creation.")
    columns = table.get("_answer_table_columns") if accepted == [identity] else None
    if columns is None:
        if not edit:
            raise work.WorkError("Select the latest accepted table answer.")
        turn_start = toolbox.session.state.get("_turn_start")
        if not isinstance(turn_start, int):
            turn_start = toolbox.session.state.get("_answer_review", {}).get("start", len(entries))
        start = max(start, turn_start)
        latest_read = next((e for e in reversed(entries[start:]) if e.get("role") == "tool"
                            and e.get("name") == "query_report_data"), {})
        latest_ref = answer_review.reference(latest_read)
        if not latest_ref or any(latest_ref[k] != v for k, v in identity.items()):
            raise work.WorkError("Select the latest successful report query from this question.")
    # IDs may repeat across provider rounds. Bind the execution and its cells.
    end = table_idx if columns is not None else len(entries)
    idx = next((i for i in range(end - 1, start - 1, -1) if entries[i].get("role") == "tool"
                and entries[i].get("name") in {"query_report_data", "query_source", "compare_source_periods"}
                and entries[i].get("tool_use_id") == identity["tool_result_id"]
                and (answer_review.reference(entries[i]) or {}).get("evidence_hash") == identity["evidence_hash"]), None)
    if idx is None:
        raise work.WorkError("Use an exact authorized report or SQL table result.")
    prov = entries[idx]["provenance"]
    if prov["kind"] == "source_query":
        if columns is None or any(e.get("role") == "tool" and e.get("name") in answer_review._DATA_READS
                                  for e in entries[table_idx + 1:]):
            raise work.WorkError("Select the latest accepted SQL table answer.")
        return _sql_report(toolbox, args, context, entries[idx], columns)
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
    return files, pin, None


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
