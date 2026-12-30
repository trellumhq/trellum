"""Private ordinary Python source tools. Saving source never executes it."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import PurePosixPath

from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction

from apps.core import roles
from apps.orgs.models import OrgAssistantConfig
from . import authoring_access as access, turns, work
from .authoring_models import PrivateInvocation
from .models import AssistantSession
from .work_models import WorkRevision

COPY_REPORT = "copy_private_report"
EDIT_REPORT = "edit_private_report"
RATE_GUIDANCE = (
    "Check the displayed units against the reviewed answer. For a percentage KPI prefer a dataset-bound "
    "KpiRow with agg='ratio', numerator and denominator columns in raw units and format='percent'. "
    "The renderer scales their ratio once. For a KpiCard or a KpiRow WITHOUT dataset_id, "
    "format='percent' takes a fraction: 0.125 displays 12.50%. If SQL already multiplied by 100 "
    "or a snapshot contains 12.5 meaning 12.5%, divide by 100 once before passing that value. "
    "For an explicit constant in a KpiRow WITH dataset_id use percentage units instead. "
    "For weighted rates calculate the ratio of totals. Check for zero denominators and missing observations."
)
COPY_GUIDANCE = (
    "For an exact separate copy of a saved private report, use copy_private_report with source_work_id, "
    "expected_source_revision and the requested title. Copy the saved private revision directly, including "
    "its charts, filters and data inputs. Do not query or recreate it from a published report. "
    "When the user explicitly asks to repair an existing copy, also supply its destination_work_id and "
    "expected_destination_revision so only that destination receives a new revision. Ask which report "
    "if the source or requested destination is ambiguous. Use the latest source revision by default, or its "
    "kept revision when requested. Use list_private_work to find the kept revision ID and list_private_revisions "
    "to find latest revision IDs. Build the returned revision with run_private_source "
    "when available. For ordinary edits, keep editing the selected work."
)

TOPICS = (
    "report-starter", "analyst", "design", "queries", "format", "generator",
    "components", "filters", "report-yaml", "private-preview", "analysis-results",
    "snapshots", "analysis",
)
QUERY_IDS = {"type": "array", "maxItems": 16, "uniqueItems": True,
             "items": {"type": "string", "format": "uuid"}}
CAPTURE_IDS = {"type": "array", "maxItems": 8, "uniqueItems": True,
               "items": {"type": "string", "format": "uuid"}}
FILES = {"type": "array", "items": {"type": "object", "properties": {
    "path": {"type": "string"}, "content": {"type": "string"}},
    "required": ["path", "content"], "additionalProperties": False}}
REPORT_DATASET = {"type": "object", "description": (
    "Use this for an authorized built report dataset. Import load_snapshot from .report_input in generator.py. "
    "The server supplies that helper and mounts the complete selected columns as {'columns': [...], 'rows': [...]} "
    "in the sandbox. On append, supply the original slug and dataset with all original columns plus any needed fields. "
    "The server regenerates report_input.py when expanding the dataset. For ordinary edits omit report_dataset "
    "and keep the same report package. The server carries forward its generated report_input.py."
), "properties": {
    "slug": {"type": "string", "description": "Existing built report slug"},
    "dataset_id": {"type": "string", "description": "Dataset from get_report_details"},
    "columns": {"type": "array", "minItems": 1, "maxItems": 16, "uniqueItems": True,
                "items": {"type": "string"}, "description": "Only the columns needed for the chart and its filters"}},
    "required": ["slug", "dataset_id", "columns"], "additionalProperties": False}


def _schema(name, description, properties, required=(), *, write=False):
    return {"name": name, "description": description, "mutates": write,
            "mutation_scope": "private" if write else None,
            "role": roles.DEVELOPER if write else roles.VIEWER,
            "input_schema": {"type": "object", "properties": properties,
                "required": list(required), "additionalProperties": False}}


AUTHORING_SCHEMAS = [
    _schema("private_source_guidance", "Read fixed package-owned guidance for ordinary Trellum Python reports or Analysis documents. No file paths, plugins or commands. Source tools save privately; they do not run code.",
            {"topic": {"type": "string", "enum": list(TOPICS)}}, ["topic"]),
    _schema("list_workspace_captures", "List chart and image evidence captures attached to this workspace conversation with IDs, stem hints, state, dimensions, provenance summaries, and user context notes (`note`).", {}),
    _schema("list_private_work", "List this user's private work in this conversation, 25 metadata records per page.", {"page": {"type": "integer"}}),
    _schema("list_private_revisions", "List a private work's revisions, 25 metadata records per page.", {"work_id": {"type": "string"}, "page": {"type": "integer"}}, ["work_id"]),
    _schema("read_private_revision", "Read an exact private source revision in this conversation. Inherited permissions are checked again.",
            {"work_id": {"type": "string"}, "revision_id": {"type": "string"}}, ["work_id", "revision_id"]),
    _schema("read_private_recipes", "Read preserved query recipes for an exact owned revision; current full inherited access is required. Does not execute queries.",
            {"work_id": {"type": "string"}, "revision_id": {"type": "string"}}, ["work_id", "revision_id"]),
    _schema("create_private_source", "Save private Trellum report source, Analysis document (reports/<slug>/report.yaml + content.md or slides.yaml), or root analysis.py. For Analysis documents, pass capture_ids of the attached evidence captures referenced as evidence/<stem>.png. Read package guidance first. Saving does not Keep, share, publish, or write Git.",
            {"files": FILES, "source_query_ids": QUERY_IDS, "capture_ids": CAPTURE_IDS,
             "report_dataset": REPORT_DATASET}, ["files"], write=True),
    _schema("rename_private_report", "Change an existing private report's display title while preserving its source, table, charts, and data. For title edits use this tool directly. Build the returned revision with run_private_source.",
            {"work_id": {"type": "string"}, "expected_revision": {"type": "string"},
             "title": {"type": "string", "minLength": 1, "maxLength": 200}},
            ["work_id", "expected_revision", "title"], write=True),
    _schema(EDIT_REPORT, "Apply small, precise edits to an existing private report. Read the exact current revision first. "
            "Each before text must occur once in its original file. Include surrounding lines if needed. "
            "Saves one new revision with unchanged files and inputs preserved. Build it with run_private_source.",
            {"work_id": {"type": "string"}, "expected_revision": {"type": "string"},
             "edits": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                 "type": "object", "properties": {
                     "path": {"type": "string", "maxLength": 512},
                     "before": {"type": "string", "minLength": 1, "maxLength": 8192},
                     "after": {"type": "string", "maxLength": 8192}},
                 "required": ["path", "before", "after"], "additionalProperties": False}}},
            ["work_id", "expected_revision", "edits"], write=True),
    _schema(COPY_REPORT, "Copy the latest or kept revision of a private report exactly, changing only its display title. "
            "Use for an explicitly requested separate copy of a private draft. To repair an explicitly named "
            "existing copy, pass both destination fields to append to that work. Build the returned revision "
            "with run_private_source. The source work is never edited.",
            {"source_work_id": {"type": "string"}, "expected_source_revision": {"type": "string"},
             "title": {"type": "string", "minLength": 1, "maxLength": 200},
             "destination_work_id": {"type": "string"}, "expected_destination_revision": {"type": "string"}},
            ["source_work_id", "expected_source_revision", "title"], write=True),
    _schema("append_private_source", "Save a complete replacement file set as the next private revision when the user requests an edit. Supply the exact expected latest revision. Omit source_query_ids or capture_ids to inherit from the parent revision; [] selects none. Saving an Analysis document queues an isolated preview automatically.",
            {"work_id": {"type": "string"}, "expected_revision": {"type": "string"}, "files": FILES,
             "source_query_ids": QUERY_IDS, "capture_ids": CAPTURE_IDS, "report_dataset": REPORT_DATASET},
            ["work_id", "expected_revision", "files"], write=True),
    _schema("save_private_table_report", "Save an editable private snapshot report from the latest accepted PostgreSQL or report-query table. Call with empty arguments to create it from that exact result. Supply work_id and expected_revision to update the same report draft with the accepted table or a freshly re-queried grouping of its source report. Call run_private_source with the returned IDs to build it.",
            {"tool_result_id": {"type": "string", "maxLength": 200}, "evidence_hash": {"type": "string", "maxLength": 64},
             "work_id": {"type": "string"}, "expected_revision": {"type": "string"}},
            [], write=True),
    _schema("run_private_source", "Request execution of an exact private Python report or analysis.py revision. Never call this for kind: analysis documents (those preview automatically on save). Never claim a result or retry an uncertain execution.",
            {"work_id": {"type": "string"}, "revision_id": {"type": "string"},
             "kind": {"type": "string", "enum": ["analysis", "report"]}},
            ["work_id", "revision_id", "kind"], write=True),
]
AUTHORING_NAMES = frozenset(s["name"] for s in AUTHORING_SCHEMAS)
PRIVATE_WRITES = frozenset(s["name"] for s in AUTHORING_SCHEMAS if s["mutates"])
PYTHON_EXECUTION_TOOLS = frozenset({
    "run_private_source",
    EDIT_REPORT,
    COPY_REPORT,
    "save_private_table_report",
})


def available(toolbox):
    return bool(toolbox.actor is not None and getattr(toolbox.session, "pk", None)
                and getattr(toolbox.session, "purpose", None) == "workspace"
                and not toolbox.is_report_bound and not toolbox.report_id)


def _context(toolbox, *, write=False):
    if not available(toolbox):
        raise PermissionDenied("Private source tools require your own persisted full-studio conversation.")
    context = dict(studio=toolbox.studio, actor=toolbox.actor, session=toolbox.session)
    current, actor, conversation = work.context(**context)
    turns.check(toolbox.session)
    config = OrgAssistantConfig.objects.filter(org_id=current.org_id, enabled=True).first()
    if config is None or write and (not config.actions_enabled or not toolbox.may_write):
        raise PermissionDenied("Private source writes are disabled by organization action policy.")
    if write:
        from apps.core.request_access import actor_studio_access
        from apps.assistant.actions import rank
        if rank(actor_studio_access(actor, current).role) < rank(roles.DEVELOPER):
            raise PermissionDenied("Private source writes require developer access.")
        work.require_repository(current)
    return context


def _accepted_result(toolbox, context):
    from . import answer_review
    from .source_models import SourceQuery

    state = toolbox.session.state
    transcript = state.get("transcript", [])
    entries = transcript[-200:]
    reply = getattr(toolbox, "reply_target", None)
    selected = answer_review.accepted_answer_index(transcript, reply)
    accepted = transcript[selected]["_answer_evidence"] if selected is not None else []
    # Also resolve answered reads from the current turn (or legacy accepted reviews)
    # when authoring runs directly in the harness loop before a final text reply.
    if not accepted and reply is None and entries:
        review = state.get("_answer_review") or {}
        if review.get("status") == "accepted":
            last = entries[-1]
            if (last.get("role") == "assistant" and last.get("stop_reason") == "stop"
                    and not last.get("_internal") and len(state["transcript"]) > review.get("start", 0)):
                accepted = review.get("evidence") or []
        if not accepted:
            turn_start = state.get("_turn_start", 0)
            if not isinstance(turn_start, int):
                turn_start = 0
            recent_refs = []
            for item in transcript[max(0, turn_start):]:
                ref = answer_review.reference(item)
                if ref:
                    recent_refs.append({"tool_result_id": ref["tool_result_id"], "evidence_hash": ref["evidence_hash"]})
            accepted = recent_refs[-16:]
    if not 0 < len(accepted) <= 16 or any(len(r.get("tool_result_id", "")) > 200 for r in accepted):
        return []
    catalog = {(r["tool_result_id"], r["evidence_hash"]): r for r in answer_review.evidence_catalog(entries)}
    refs = [catalog.get((r["tool_result_id"], r["evidence_hash"])) for r in accepted]
    if not all(refs):
        return []
    answer_review.recheck(toolbox, refs)
    queries = [r["context"]["query_id"] for r in refs if r["context"]["kind"] == "source_query"]
    if queries:
        work.provenance_for(queries, **context)
        live_count = SourceQuery.objects.filter(
            pk__in=queries, session=context["session"], result_expired_at__isnull=True,
        ).count()
        if live_count != len(set(queries)):
            return []
    return [
        {"tool_result_id": r["tool_result_id"], "evidence_hash": r["evidence_hash"],
         "kind": r["context"]["kind"],
         **({"source_query_id": r["context"]["query_id"]} if r["context"]["kind"] == "source_query" else {})}
        for r in refs
    ]


def followup_context(toolbox):
    """Prompt metadata only. Every write and build still resolves its own authority."""
    from . import context_refs

    selected = [ref for ref in getattr(toolbox, "context_refs", ()) if ref["kind"] == "work"]
    context = _context(toolbox, write=True)
    access.inherited(toolbox)
    result = {}
    target = getattr(toolbox, "private_edit_work_id", None)
    if getattr(toolbox, "private_edit_needs_target", False):
        result["draft_selection_needed"] = "Ask the user to select the report draft to edit."
    elif selected:
        # Explicit pins win even if the user attached more than one candidate.
        drafts = context_refs.resolve(selected, **context)
        result["selected_drafts"] = [
            {"work_id": row["work_id"], "revision_id": row["revision"], "kind": row["output_kind"]}
            for row in drafts
        ]
    elif target:
        latest = WorkRevision.objects.filter(
            work_id=target,
            work__session=context["session"], work__studio=context["studio"],
            work__org_id=context["studio"].org_id, work__user=context["actor"],
            source_kind="report",
        ).order_by("-number").values("work_id", "pk", "provenance").first()
        if latest:
            access.authorize(latest["provenance"], **context)
            result["most_recent_report_draft"] = {
                "work_id": str(latest["work_id"]), "revision_id": str(latest["pk"]), "kind": "report",
            }
    accepted = _accepted_result(toolbox, context)
    if accepted:
        result["last_accepted_result"] = accepted
    return result


def _ordinary(files):
    from . import document_source

    normalized, _, _ = work.validate_files(files)
    # These are names within an encrypted revision, never host filesystem paths.
    # Keep ordinary package inputs; do not admit dependency installers/plugins.
    paths = {f["path"] for f in normalized}
    if any(p.split("/")[0].casefold() == "snapshots" for p in paths):
        raise work.WorkError("The snapshots directory is reserved for trusted query inputs.")
    if document_source.is_analysis_document_files(normalized):
        return normalized
    reports = any(p.split("/")[-1] == "generator.py" for p in paths)
    if "analysis.py" in paths:
        if reports or any(not p.endswith(".py") for p in paths):
            raise work.WorkError("Analysis accepts analysis.py and Python helpers only, without report source.")
    elif not reports:
        raise work.WorkError("Provide ordinary Trellum report source including generator.py, an Analysis document (report.yaml + content.md or slides.yaml), or root analysis.py.")
    if any(not (f["path"].endswith(".py") or f["path"].split("/")[-1] == "report.yaml") for f in normalized):
        raise work.WorkError("Private report authoring accepts Python source and report.yaml only.")
    return normalized


def _snapshot_bounds(ids, context):
    """Match the controller's cumulative snapshot budget before saving inputs."""
    from .analysis_controller import MAX_SNAPSHOTS, MAX_SNAPSHOT_BYTES
    from .source_models import SourceQuery
    if len(ids) > MAX_SNAPSHOTS:
        raise work.WorkError("Inherited query inputs exceed the 16-snapshot execution limit.")
    total = 0
    for result in SourceQuery.objects.filter(pk__in=ids, session=context['session'],
            studio=context['studio'], user=context['actor']).values_list('result', flat=True):
        from .query_recipes import snapshot_bytes
        total += len(snapshot_bytes(result))
        if total > MAX_SNAPSHOT_BYTES:
            raise work.WorkError("Inherited query inputs exceed the 8 MiB execution limit.")


def _edit_report(saved, edits):
    """Resolve every match against the same immutable parent before applying any."""
    from .table_reports import DATASET_INPUT, INPUT

    files = saved["files"]
    if work.digest(files) != saved["source_hash"] or work.source_kind(files) != "report":
        raise work.WorkError("Select an intact private Python report revision to edit.")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 12:
        raise work.WorkError("Supply between one and twelve report edits.")
    sources = {f["path"]: f["content"] for f in files}
    ranges = {}
    for edit in edits:
        if (not isinstance(edit, dict) or set(edit) != {"path", "before", "after"}
                or not all(isinstance(s, str) for s in edit.values())):
            raise work.WorkError("Each edit requires a path, before text and after text.")
        path, before, after = edit["path"], edit["before"], edit["after"]
        if path not in sources or PurePosixPath(path).name in {DATASET_INPUT, PurePosixPath(INPUT).name}:
            raise work.WorkError("Edit an existing report file. Generated input helpers are read-only.")
        if not before or before == after or max(len(before), len(after)) > 8192:
            raise work.WorkError("Provide a distinct replacement for a non-empty passage of up to 8192 characters.")
        source = sources[path]
        start = source.find(before)
        if start < 0 or source.find(before, start + 1) >= 0:
            raise work.WorkError("The passage must match exactly once. Read the revision and include more context.")
        ranges.setdefault(path, []).append((start, start + len(before), after))
    for path, replacements in ranges.items():
        end = len(sources[path])
        for start, stop, replacement in sorted(replacements, reverse=True):
            if stop > end:
                raise work.WorkError("Report edits overlap. Combine them into one replacement.")
            sources[path] = sources[path][:start] + replacement + sources[path][stop:]
            end = start
    result = _ordinary([{"path": path, "content": content} for path, content in sources.items()])
    if work.digest(result) == saved["source_hash"]:
        raise work.WorkError("These edits would leave the report unchanged.")
    return result


def _rename_report(files, title):
    from trellum.preview.analysis_document import parse_bounded_yaml
    import yaml

    title = title.strip()
    if not 1 <= len(title) <= 200 or not title.isprintable():
        raise work.WorkError("Use a single-line report title of up to 200 characters.")
    manifests = [f for f in files if f["path"].split("/")[-1] == "report.yaml"]
    if len(manifests) != 1 or work.source_kind(files) not in {"report", "analysis_document"}:
        raise work.WorkError("Choose a private report revision with one report.yaml manifest.")
    manifest = manifests[0]
    content = manifest["content"]
    try:
        config = parse_bounded_yaml(content)
        if not isinstance(config, dict):
            raise ValueError
        node = yaml.compose(content, Loader=yaml.SafeLoader)
        quoted = json.dumps(title, ensure_ascii=False)
        name = next((value for key, value in node.value if key.value == "name"), None)
        if name is None:
            start = node.start_mark.index
            if node.flow_style:
                start += 1
                entry = "name: " + quoted + (", " if node.value else "")
            else:
                entry = "name: " + quoted + "\n" + " " * node.start_mark.column
            updated = content[:start] + entry + content[start:]
        else:
            start, end = name.start_mark.index, name.end_mark.index
            newline = "\n" if content[start:end].endswith("\n") else ""
            updated = content[:start] + quoted + newline + content[end:]
        if parse_bounded_yaml(updated) != {**config, "name": title}:
            raise ValueError
    except (ValueError, yaml.YAMLError):
        raise work.WorkError("The report manifest cannot be renamed safely.") from None
    return [{**f, "content": updated} if f is manifest else f for f in files]


def _copy_input(args, context):
    from apps.runner.analysis_backend import AnalysisError
    from apps.runner.analysis_layout import report_config
    from . import table_reports

    source = work._work(args["source_work_id"], context["studio"], context["actor"], context["session"])
    revision = work._revision(args["expected_source_revision"], source)
    access.authorize(revision.provenance, **context)
    files = _ordinary(revision.content)
    paths = {PurePosixPath(item["path"]): item["content"] for item in files}
    generators = [path for path in paths if path.name == "generator.py"]
    if len(generators) != 1 or revision.source_kind not in (None, "", "report") or work.digest(files) != revision.source_hash:
        raise work.WorkError("Choose an intact private Python report revision to copy.")
    root = generators[0].parent
    manifest = root / "report.yaml"
    if manifest not in paths or any(not path.is_relative_to(root) for path in paths):
        raise work.WorkError("Choose a private report revision with one complete report package.")
    try:
        report_config(paths[manifest])
    except AnalysisError:
        raise work.WorkError("The source report manifest is invalid.") from None
    files = _rename_report(files, args["title"])
    _, dataset = table_reports._dataset_input(files)
    if dataset is not None:
        if table_reports.snapshot_pin(dataset) not in revision.provenance:
            raise PermissionDenied("This revision has no access to the selected report dataset.")
        files = table_reports.preserve_dataset_input(revision, files, context)
    return source, revision, files


@transaction.atomic
def mutate(toolbox, name, args):
    work.lock_scope()
    # Serialize generation replacement, result identity and source mutation.
    AssistantSession.objects.select_for_update().get(pk=toolbox.session.pk)
    context = _context(toolbox, write=True)
    pins = access.inherited(toolbox)
    response, call = getattr(toolbox, "response_identity", None), getattr(toolbox, "call_identity", None)
    if (type(response) is not str or re.fullmatch("[a-f0-9]{64}", response) is None
            or type(call) is not str or not 1 <= len(call) <= 200):
        raise work.WorkError("Private writes require a durable provider response and call identity.")
    from . import table_reports
    copying = name == COPY_REPORT
    destination = args.get("destination_work_id") if copying else args.get("work_id")
    expected_key = "expected_destination_revision" if copying else "expected_revision"
    if copying and ("destination_work_id" in args) != (expected_key in args):
        raise work.WorkError("Supply both the destination work ID and its expected latest revision.")
    _check_work_target(toolbox, {"work_id": destination})
    expected = uuid.UUID(args[expected_key]) if expected_key in args else None
    parent = copy_revision = None
    expanding_dataset = name == "append_private_source" and "report_dataset" in args
    table_query_ids = None
    if copying:
        copy_source, copy_revision, files = _copy_input(args, context)
        if expected and uuid.UUID(destination) == copy_revision.work_id:
            raise work.WorkError("Choose a destination different from the source report.")
        pins = access.merge(copy_revision.provenance, pins)
    elif name == "rename_private_report":
        files = _rename_report(work.read_revision(destination, expected, **context)["files"], args["title"])
    elif name == EDIT_REPORT:
        files = _edit_report(work.read_revision(destination, expected, **context), args["edits"])
        parent_work = work._work(destination, context["studio"], context["actor"], context["session"])
        parent = work._revision(expected, parent_work)
        files = table_reports.preserve_dataset_input(parent, files, context)
    elif name == table_reports.NAME:
        files, snapshot, table_query_ids = table_reports.prepare(toolbox, args, context)
        if snapshot:
            pins = access.merge(pins, [snapshot])
    else:
        files = _ordinary(args["files"])
        if name == "append_private_source":
            parent_work = work._work(args["work_id"], context["studio"], context["actor"], context["session"])
            parent = work._revision(expected, parent_work)
        if "report_dataset" in args:
            files, snapshot = table_reports.bind_dataset(toolbox, args["report_dataset"], files, context, previous=parent)
            pins = access.merge(pins, [snapshot])
        elif parent is not None:
            files = table_reports.preserve_dataset_input(parent, files, context)
    kind = work.source_kind(files)
    if "capture_ids" in args and kind != "analysis_document":
        raise work.WorkError("capture_ids can only be passed when saving an Analysis document (kind: analysis).")
    selected = table_query_ids if table_query_ids is not None else args.get("source_query_ids", [])
    if not isinstance(selected, list) or len(selected) > 16:
        raise work.WorkError("Select at most 16 successful source queries from this chat.")
    try:
        selected = sorted({str(uuid.UUID(value)) for value in selected})
    except (ValueError, TypeError, AttributeError):
        raise work.WorkError("Select valid source query IDs.") from None

    selected_capture_ids = None
    if "capture_ids" in args:
        raw_caps = args["capture_ids"]
        if not isinstance(raw_caps, list) or len(raw_caps) > 8:
            raise work.WorkError("Select at most 8 workspace captures.")
        try:
            selected_capture_ids = sorted({str(uuid.UUID(value)) for value in raw_caps})
        except (ValueError, TypeError, AttributeError):
            raise work.WorkError("Select valid workspace capture IDs.") from None

    # IDs select inputs; only server-resolved policies provide authority.
    pins = work.provenance_for(selected, inherited=pins, **context)
    normalized = {"files": files}
    if table_query_ids is not None or "source_query_ids" in args:
        normalized["source_query_ids"] = selected
    if "capture_ids" in args:
        normalized["capture_ids"] = selected_capture_ids
    if expected:
        normalized.update(work_id=str(uuid.UUID(destination)), expected_revision=str(expected))
    if copying:
        normalized.update(source_work_id=str(copy_revision.work_id), expected_source_revision=str(copy_revision.pk))
    argument_hash = work.digest({"tool": name, "arguments": normalized})
    identity = dict(session=toolbox.session, generation=toolbox.session._turn_token,
                    response_identity=response, call_identity=call)
    old = PrivateInvocation.objects.filter(**identity).first()
    if old is not None:
        if old.argument_hash != argument_hash or old.expected_revision != expected or old.tool != name:
            raise work.WorkError("This invocation identity was already used with different arguments.")
        # Reconciliation cannot disclose a revoked or deliberately discarded revision.
        source = work._work(old.result["work_id"], context["studio"], context["actor"], context["session"])
        revision = work._revision(old.result["revision_id"], source)
        work.provenance_for((), inherited=revision.provenance, **context)
        if expected:
            from . import context_refs
            context_refs.advance_work(toolbox, source.pk, expected, revision.pk)
        return old.result
    active_report = getattr(toolbox, "active_report", None)
    if active_report and getattr(toolbox, "private_edit_work_id", None):
        # The turn can advance its own pin after a save. It cannot adopt a revision
        # that arrived from a different turn between the authorization check and this lock.
        pin = next((ref for ref in toolbox.context_refs if ref["id"] == active_report["id"]), None)
        if pin is None or pin["revision"] != str(expected):
            raise work.WorkError("Use the open report's exact revision as the parent.")
    if (copying and copy_source.kept_revision_id != copy_revision.pk
            and WorkRevision.objects.filter(work=copy_source, number__gt=copy_revision.number).exists()):
        raise work.WorkError("The source report changed. Use its latest or kept revision.")
    if (PrivateInvocation.objects.filter(session=toolbox.session).count() >= 512
            or PrivateInvocation.objects.filter(session__org_id=toolbox.studio.org_id).count() >= 8192):
        raise work.WorkLimitReached("Private invocation history is full; start a new conversation or discard unneeded conversations.")
    if expected:
        if parent is None:
            parent_work = work._work(normalized['work_id'], context['studio'], context['actor'], context['session'])
            parent = work._revision(expected, parent_work)
        pins = access.merge(parent.provenance, pins)
        work.provenance_for((), inherited=pins, **context)
        parent_kind = parent.source_kind
        if copying and not parent_kind:
            parent_kind = work.source_kind(parent.content)
        if (copying or parent_kind) and parent_kind != kind:
            raise work.WorkError("Keep analysis documents, Python analysis, and report source in separate private work.")
    if expanding_dataset:
        if WorkRevision.objects.filter(work_id=parent.work_id, number__gt=parent.number).exists():
            raise work.WorkError("The work changed; use its latest revision as the parent.")
        table_reports.mount_dataset(files, pins, **context)

    if kind != "analysis_document":
        from . import private_runtime
        runtime_state = private_runtime.availability()
        if not runtime_state["available"]:
            raise work.WorkError(runtime_state["message"])

    capture_bindings = ()
    doc_meta = None
    if kind == "analysis_document":
        from . import document_captures, document_source
        from .document_models import RevisionCapture
        cap_ids = selected_capture_ids
        if cap_ids is None:
            cap_ids = (
                [str(cid) for cid in RevisionCapture.objects.filter(revision=parent).order_by('stem').values_list('capture_id', flat=True)]
                if parent is not None else []
            )
        capture_bindings, cap_pins, cap_rows = document_captures.resolve_for_save(cap_ids, **context)
        if cap_pins:
            pins = access.merge(pins, cap_pins)
            work.provenance_for((), inherited=pins, **context)
        doc_meta = document_source.validate_analysis_document(
            files,
            captures=[(stem, row) for (_, stem), row in zip(capture_bindings, cap_rows)],
        )

    from .query_recipes import query_ids, selection
    if kind == "analysis_document":
        if selected:
            raise work.WorkError("source_query_ids is not used for Analysis documents (kind: analysis).")
        selected = []
    elif table_query_ids is not None or 'source_query_ids' in args:
        selected = selection(selected, pins)
    elif copying:
        selected = selection(copy_revision.snapshot_query_ids, copy_revision.provenance)
    elif parent is not None:
        selected = selection(parent.snapshot_query_ids, pins)
    else:
        selected = []
    # A copy retains the original bindings even if a snapshot needs refresh before its next build.
    if not copying:
        _snapshot_bounds(selected, context)

    work_pins = pins
    preserved_ids = {p["id"] for revision in (parent, copy_revision) if revision is not None
                     for p in revision.provenance or []}
    extra_query_ids = [qid for qid in query_ids(pins) if qid not in selected and qid not in preserved_ids]
    if extra_query_ids:
        from .source_models import SourceQuery
        expired_grants = {
            str(row['pk']): {"id": f"grant:{row['grant_id']}", "policy": row['policy_fingerprint']}
            for row in SourceQuery.objects.filter(
                pk__in=extra_query_ids, result_expired_at__isnull=False
            ).values('pk', 'grant_id', 'policy_fingerprint')
        }
        if expired_grants:
            work_pins = access.merge(
                [expired_grants.get(p['id'], p) for p in pins]
            )

    from .storage import tool_admission
    tool_admission(toolbox, name, args)
    revision_input = dict(files=files, dependencies=work_pins, source_query_ids=selected, captures=capture_bindings)
    if copying:
        revision_input["recipe_source"] = copy_revision.work_id
    if expected is None:
        source, revision = work.create_work(**context, **revision_input)
    else:
        source = work._work(normalized["work_id"], context["studio"], context["actor"], context["session"])
        revision = work.append_revision(
            source, parent_revision=expected, **context, **revision_input,
        )
    result = dict(
        status="saved_privately",
        executed=False,
        source_kind=kind,
        work_id=str(source.pk),
        revision_id=str(revision.pk),
        number=revision.number,
        source_hash=revision.source_hash,
        snapshot_query_ids=revision.snapshot_query_ids,
        message="Private source revision saved. It has not been run.",
    )
    if doc_meta is not None:
        result["document_format"] = doc_meta["format"]
        result["capture_stems"] = doc_meta["stems"]
    # A failure here rolls source and audit records back; a lost acknowledgement
    # after commit is resolved from this row, never by repeating the mutation.
    turns.check(toolbox.session)
    PrivateInvocation.objects.create(**identity, argument_hash=argument_hash, expected_revision=expected, tool=name, result=result)
    if expected:
        from . import context_refs
        context_refs.advance_work(toolbox, source.pk, expected, revision.pk)
    toolbox.private_draft = {
        "work": result["work_id"],
        "revision": result["revision_id"],
        "kind": result.get("source_kind") or "report",
    }
    return result


def _check_work_target(toolbox, args):
    if getattr(toolbox, "private_edit_needs_target", False):
        raise work.WorkError("Select the report draft you want to edit.")
    target = getattr(toolbox, "private_edit_work_id", None)
    if target and args.get("work_id") != target:
        raise work.WorkError("Use the selected private report's work ID and revision.")


def execute(toolbox, name, args):
    try:
        schema = next(s for s in AUTHORING_SCHEMAS if s["name"] == name)["input_schema"]
        from .llm import _validate_arguments
        _validate_arguments(args, schema)
        if set(args) - set(schema["properties"]):
            raise work.WorkError("Unexpected private source argument.")
        context = _context(toolbox, write=name in PRIVATE_WRITES)
        if name == "run_private_source":
            from .private_runs import admit
            _check_work_target(toolbox, args)
            payload = admit(toolbox, args)
        elif name in PRIVATE_WRITES:
            payload = mutate(toolbox, name, args)
            if payload.get("source_kind") == "analysis_document":
                from . import document_preview
                from .preview_process import PreviewUnavailable
                try:
                    job = document_preview.admit(
                        payload["work_id"],
                        payload["revision_id"],
                        idempotency_key=f"save:{payload['revision_id']}",
                        **context,
                    )
                    payload = dict(payload)
                    payload["preview_preparation"] = {"id": str(job.pk), "state": job.state}
                    payload["message"] = "Analysis draft saved and queued for isolated preview."
                except (PreviewUnavailable, work.WorkLimitReached, work.WorkError) as exc:
                    payload = dict(payload)
                    payload["preview_warning"] = str(exc)
        elif name == "list_workspace_captures":
            access.inherited(toolbox)
            from . import document_captures
            captures, all_pins = document_captures.list_captures(**context, include_pins=True)
            if all_pins:
                access.remember(toolbox, all_pins)
            payload = {"captures": captures, "count": len(captures)}
        elif name == "private_source_guidance":
            if args["topic"] not in TOPICS:
                raise work.WorkError("Choose an allowlisted package guidance topic.")
            from trellum.agent import agentdoc
            from trellum import __version__
            from trellum.validation.private_preview import VERSION
            from . import private_runtime
            runtime_state = private_runtime.availability()
            runtime_active = bool(runtime_state.get("available"))
            snapshots_guidance = (
                "Select succeeded same-chat source_query_ids when saving source. The server resolves "
                "current policies and retains all inherited dependencies. Inputs use "
                "snapshots/<query UUID>.json containing the query result JSON ({'columns': [...], 'rows': [...]}), "
                "sorted by query identity. Read them in reports/<slug>/generator.py via "
                "Path('snapshots/<query UUID>.json') or Path(os.environ['TRELLUM_SNAPSHOTS_DIR']) / '<query UUID>.json' "
                "(and in root analysis.py via Path(os.environ['TRELLUM_SNAPSHOTS_DIR']) / '<query UUID>.json'). "
                "Selected query inputs count toward 16 snapshots and 8 MiB total serialized bytes. "
                "Each query snapshot holds up to 5,000 scalar rows (2 MiB), even though chat displays only the "
                "first 50 preview rows — so multi-dimensional breakdowns (e.g. 90 days x country x channel) run "
                "cleanly in one query without chunking or packing rows into JSON/arrays (call query_source one at a time). "
                "The snapshots directory is reserved. Analysis uses root analysis.py and Python helpers "
                "and writes result.json with trellum.analysis_results.export_analysis_result. "
                "No credentials, installers, host commands or live connections are supplied. "
                + (
                    "Saving does not execute code; call run_private_source on the saved revision to execute it "
                    "in the isolated sandbox and render a private report preview."
                    if runtime_active
                    else f"Saving does not execute code. {runtime_state['message']}"
                )
            )
            if args["topic"] == "report-starter":
                preview_v1_note = (
                    "Private report previews use the native preview profile. "
                    "Use ONLY these 14 native components with these exact keyword names:\n"
                    "- DataSource(id='...', df=df)  # must precede its consumers in tree order\n"
                    "- FilterBar(dataset_id='...', df=df, filters=[{'column':'...','type':'date_range'|'dropdown'|'toggle'|'slider','label':'...'}], propagate_to={'other_ds': {'src_col': 'dst_col'}})  # slider needs a varying numeric column; optional format='number'|'currency'|'percent'\n"
                    "- KpiRow(kpis=[{'label':'...','column':'...','agg':'sum'|'abssum'|'count','format':'currency'|'number'|'percent','precision':0,'sub':'...'} "
                    "or {'label':'...','agg':'ratio','numerator':'...','denominator':'...','format':'percent','precision':2,'sub':'...'} "
                    "or {'label':'...','value':123,'format':'...','sub':'...'}], dataset_id='...', static=False)  # parameter is kpis=, NOT metrics=; dicts only, NOT KpiCard\n"
                    "- LineChart(df=df, x='...', y=['col'], y_labels=['Label'], title='...', dataset_id='...', colors=['#RRGGBB'], y_format='currency'|'percent'|'number', height='compact'|'balanced'|'roomy', header_context='...')  # y_labels is a list of strings matching y, NOT a dict\n"
                    "- BarChart(df=df, x='...', y='col', title='...', y_cols=[...], y_labels=[...], horizontal=False, stacked=False, net_color=False, dataset_id='...', y_format='number'|'currency'|'percent', sort='desc'|'asc', top_n=10, show_labels=False, show_values=True, header_context='...')\n"
                    "  For ratios of filtered sums omit y and use dataset_id and ratios=[{'numerator':'numeric_col','denominator':'numeric_col','label':'...'}] on an unstacked BarChart.\n"
                    "- StackedBar(df=df, x='...', y_cols=['col'], title='...', dataset_id='...', stack_by='dim_col', stack_by_options={'Label':'col'}, normalize_toggle=True, value_format='number'|'currency'|'percent', show_totals=False, header_context='...')\n"
                    "- ComboChart(df=df, x='...', bar_cols=['col1'], line_cols=['col2'], title='...', bar_labels=['...'], line_labels=['...'], bar_format='number', line_format='percent', left_axis_label='...', right_axis_label='...', dataset_id='...', header_context='...')\n"
                    "- AreaChart(df=df, x='...', y=['col'], title='...', y_labels=['...'], stacked=True, dataset_id='...', y_format='number'|'currency'|'percent', header_context='...')\n"
                    "- DoughnutChart(df=df, label='dim_col', value='metric_col', title='...', dataset_id='...', center_total=True, center_label='Total', value_format='number'|'currency'|'percent', show_labels=True, header_context='...')\n"
                    "- ComparisonTable(df=df, title='...', value_col='current', compare_cols=['delta_pct'], columns=[...], dataset_id='...', row_limit=20)  # automatic green/red comparison styling\n"
                    "- DataTable(df=df, title='...', dataset_id='...', columns=[...], max_rows=50, sortable=True, searchable=True)  # only when row-level lookup is needed\n"
                    "- Grid(children=[...], columns=2)  # parameter is children=, columns 1-4\n"
                    "- Panel(children=[...], title='...')\n"
                    "- Section(title='...', children=[...], collapsible=False, default_collapsed=False)\n"
                    "Set report subtitle via ctx.header_meta['subtitle'] = '...' (report title comes from report.yaml name). "
                    "Currency formatting: format='currency' / y_format='currency' ALWAYS prefixes '$' (USD). For EUR, GBP, or other non-USD currencies, use format='number' / y_format='number' and put the currency code (e.g. 'EUR') in the KPI label/sub and chart header_context. "
                    "Date columns: FilterBar date_range REQUIRES typed Python date objects (df['day'] = pd.to_datetime(df['day']).dt.date), NOT plain strings. "
                    "Unsupported in native preview: RawHTML, header_summary, category_colors, annotations, trend_line, ratios on LineChart, custom themes."
                )
                # The tool reply is bounded. Keep the actual renderer contract and input layout ahead
                # of the longer standalone guides, even as the guides grow.
                parts = ["# Private report units\n\n" + RATE_GUIDANCE,
                         "# private-preview-v1\n\n" + preview_v1_note,
                         "# snapshots\n\n" + snapshots_guidance,
                         "# Copying a private report\n\n" + COPY_GUIDANCE]
                for sub in ("analyst", "design", "generator", "components", "report-yaml"):
                    section = agentdoc.guide(sub)
                    if section is not None:
                        parts.append(f"# {sub}\n\n{section.render()}")
                guidance = "\n\n---\n\n".join(parts)
                if len(guidance) > 32000:
                    guidance = (guidance[:31800].rsplit("\n", 1)[0] +
                        "\n\nFurther details available via private_source_guidance by topic: "
                        "analyst, design, generator, components, report-yaml.")
            elif args["topic"] == "analysis-results":
                from importlib.resources import files
                guidance = files("trellum").joinpath("docs", "analysis-results.md").read_text(encoding="utf-8")
            elif args["topic"] == "snapshots":
                guidance = snapshots_guidance
            elif args["topic"] == "private-preview":
                from importlib.resources import files
                guidance = files("trellum").joinpath("docs", "native-private-preview.md").read_text(encoding="utf-8")
            elif args["topic"] == "analysis":
                guidance = (
                    "# Creating a Portal Analysis (`kind: analysis`)\n\n"
                    "Analyses are read-only narrative findings or slide decks that reference chart evidence "
                    "captured in this workspace conversation (or standalone findings with no captures).\n\n"
                    "1. Call `list_workspace_captures` to see attached captures, their `id`, `stem_hint`, `provenance_summary`, and any user-provided `note` explaining what to highlight or how to use each chart (follow those notes carefully when writing or placing charts).\n"
                    "2. Author two files under `reports/<slug>/` (lowercase slug matching directory name):\n"
                    "   - `reports/<slug>/report.yaml`: `kind: analysis`, `slug: <slug>`, `name: <Title>`, "
                    "`format: article` (default) or `presentation`, optional `presentation_view: document | slides`, "
                    "`author`, `description`, `category`, `tags`. Do NOT include `generator.py`, `schedule`, or `data_sources`.\n"
                    "   - For `format: article`: `reports/<slug>/content.md` written in clean Markdown. Reference attached "
                    "captures using `![Descriptive caption](evidence/<stem_hint>.png)`. External image URLs and raw HTML are disabled.\n"
                    "   - For `format: presentation`: `reports/<slug>/slides.yaml` with `version: 1` and `slides:` "
                    "(up to 64 slides; layouts `title`, `text`, `image`, `image-text`; each slide needs unique `id`, `layout`, `title`; "
                    "`image` and `image-text` use `image: evidence/<stem_hint>.png` and `alt: ...`).\n"
                    "3. Call `create_private_source` (or `append_private_source` for edits) with `capture_ids` set to ONLY the capture IDs "
                    "actually referenced as `evidence/<stem>.png` (every bound capture must appear in the document).\n"
                    "4. Saving validates and queues an isolated native preview automatically; do NOT call `run_private_source`."
                )
            else:
                section = agentdoc.guide(args["topic"])
                if section is None:
                    raise work.WorkError("Package guidance is unavailable.")
                guidance = section.render()
            payload = {"topic": args["topic"], "guidance": guidance[:32000],
                       "package_version": __version__, "private_preview_version": VERSION,
                       "compatibility": "Ordinary Trellum BaseReport.generate(ctx) report source or analysis.py with the package analysis-result contract. Saving does not execute, validate or preview it."}
        elif name in ("list_private_work", "list_private_revisions"):
            page = (work.list_work(**context, page=args.get("page", 1)) if name == "list_private_work" else
                    work.list_revisions(args["work_id"], **context, page=args.get("page", 1)))
            payload = {"items": list(page.object_list), "page": page.number, "pages": page.paginator.num_pages}
        else:
            # A retained legacy chat may have source but no representable
            # record of the context used to author it. Do not feed it back to
            # a model under a newly initialized context.
            access.inherited(toolbox)
            if name == 'read_private_recipes':
                from .query_recipes import read
                payload = read(args['work_id'], args['revision_id'], **context)
            else:
                payload = work.read_revision(args["work_id"], args["revision_id"], **context)
            source = work._work(args["work_id"], context["studio"], context["actor"], context["session"])
            row = work._revision(args["revision_id"], source)
            access.remember(toolbox, row.provenance)
            if name == "read_private_revision":
                payload["snapshot_query_ids"] = row.snapshot_query_ids
        turns.check(toolbox.session)
        return json.dumps(payload, cls=DjangoJSONEncoder)
    except (PermissionDenied, work.WorkError) as exc:
        return "Error: " + str(exc)
    except Exception:
        return "Error: Private source operation is unavailable; no uncertain write will be retried automatically."
