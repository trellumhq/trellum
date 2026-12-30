"""Assistant source tools share durable jobs and the caller's current grants."""
from __future__ import annotations

import json
import re
import uuid

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from apps.assistant import source_queries
from apps.assistant.source_day_lookup import SCHEMA as DAY_LOOKUP_SCHEMA
from apps.assistant.source_access import discoverable_restricted_sources, grants_for
from apps.assistant.source_models import SQL_SOURCE_TYPES
from apps.core import roles


DEFERRED_RESULT = (
    "Not executed (deferred): one source read runs at a time. Wait for the pending source read to finish, "
    "then request this tool one at a time if still needed."
)


def _schema(name, description, properties, required=()):
    return {"name": name, "description": description, "mutates": False, "role": roles.VIEWER,
            "input_schema": {"type": "object", "properties": properties, "required": list(required)}}


SOURCE_SCHEMAS = [
    _schema("list_data_sources", "List data sources you may read (SQL databases including Vertica, read-only HTTP APIs, uploaded/repo files, Google Sheets, and OneDrive/SharePoint files). Source IDs are grant IDs. Use search to narrow a truncated list.", {"search": {"type": "string"}}),
    _schema("describe_source", "Read source schema metadata: table and column names/types for a SQL database source, or sheet/tab names, column headers, inferred types, and row counts for a file, Google Sheets, or OneDrive/SharePoint source. Starts a durable read; the application waits or resumes automatically. Call only ONE source read tool per turn (never in parallel). Never query or read a source before understanding its schema. For Vertica, start with a meaningful word from the question or a known qualified relation name. If the results are empty, truncated, or preview_truncated, refine the search before concluding metadata is unavailable. A column search may omit other fields on the same relation. Search its qualified name to inspect remaining columns needed for the query.",
            {"source_id": {"type": "integer"},
             "search": {"type": "string", "minLength": 1, "maxLength": 256,
                        "description": "Vertica only. Search qualified relation or column names case-insensitively with up to 8 literal words and 256 UTF-8 bytes."}}, ["source_id"]),
    _schema("compare_source_periods", "Compare two adjacent equal-length calendar periods from one authorized PostgreSQL "
            "relation. Use a documented additive numeric measure and DATE column, summing all rows without filters. "
            "End at the latest source date unless an explicit end date is requested. Returns dates, totals, change "
            "and percentage change as evidence. For filtered, joined or differently defined metrics use query_source.",
            {"source_id": {"type": "integer"}, "relation": {"type": "string", "description": "schema.table"},
             "date_column": {"type": "string"}, "value_column": {"type": "string"},
             "days": {"type": "integer", "minimum": 1, "maximum": 366}, "end_date": {"type": "string"}},
            ["source_id", "relation", "date_column", "value_column", "days"]),
    _schema("query_source", "Run ONE read-only analytical SELECT or CTE per turn against an authorized SQL database source, using that source's dialect and exact qualified table names discovered via describe_source (never call multiple source read tools in parallel — wait for the result first). Return scalar columns only: JSON/array aggregators such as jsonb_agg, json_agg, array_agg, string_agg, and jsonb_build_array are not allowed. Each query fetches up to 5,000 rows (2 MiB) into the full sandbox snapshot (snapshots/<query UUID>.json) while returning a compact 50-row preview in chat. The application handles waiting; do not repeatedly submit the same query.",
            {"source_id": {"type": "integer"},
             "sql": {"type": "string", "description": "Read-only SQL SELECT or CTE query in the source's dialect. Always qualify every table as schema.table using the exact schema from describe_source (e.g. main.table_name for SQLite)."},
             "day_lookup": DAY_LOOKUP_SCHEMA}, ["source_id"]),
    _schema("fetch_api_source", "Run ONE read-only HTTPS request per turn against an authorized HTTP API data source (never call multiple source read tools in parallel — wait for the result first). Credentials are injected securely by the worker and never exposed to the model or sandbox. Specify a path starting with '/', optional scalar query params, optional json_path (dot-separated path such as 'rates', 'daily', 'data.results', or '1' to select a nested array/object), and optional method='POST' + JSON body only when allow_post is true. Results are normalized into up to 5,000 scalar rows (2 MiB) saved as a full sandbox snapshot (snapshots/<query UUID>.json) with a 50-row chat preview.",
            {"source_id": {"type": "integer"}, "path": {"type": "string"},
             "query": {"type": "object"}, "method": {"type": "string", "enum": ["GET", "POST"]},
             "body": {"type": "object"}, "json_path": {"type": "string"}}, ["source_id", "path"]),
    _schema("read_tabular_source", "Read rows from ONE authorized file (CSV, Excel, Parquet), Google Sheets, or OneDrive/SharePoint data source per turn (never call multiple source read tools in parallel — wait for the result first). Credentials stay strictly inside the worker and never enter the sandbox. Use describe_source first to inspect sheet names and columns. Optional parameters: sheet (exact worksheet/tab name for Excel/Sheets/OneDrive), columns (list of column names to project), limit (1-5000, default 5000), and offset (0-100000). Results are saved as a full sandbox snapshot (snapshots/<query UUID>.json, up to 5,000 rows / 2 MiB) with a 50-row chat preview.",
            {"source_id": {"type": "integer"}, "sheet": {"type": "string"},
             "columns": {"type": "array", "items": {"type": "string"}},
             "limit": {"type": "integer"}, "offset": {"type": "integer"}}, ["source_id"]),
    _schema("suggest_source_access_request", "Present an interactive chat card to configure or request AI access for a restricted discoverable data source. Read-only: never creates a request or grants access directly.",
            {"datasource_name": {"type": "string"}, "reason": {"type": "string"}}, ["datasource_name"]),
]
SOURCE_NAMES = frozenset(s["name"] for s in SOURCE_SCHEMAS)


def available(toolbox):
    return bool(toolbox.actor is not None and toolbox.session is not None
                and getattr(toolbox.session, "purpose", None) == "workspace"
                and not toolbox.is_report_bound and not toolbox.report_id)


def period_comparison_available(toolbox):
    return available(toolbox)


def remember_grants(toolbox, grants):
    from apps.assistant.source_access import policy_fingerprint
    pins = toolbox.session.state.setdefault("_source_policies", {})
    current = {str(grant.pk): policy_fingerprint(grant) for grant in grants}
    if any(key in pins and pins[key] != value for key, value in current.items()):
        raise PermissionDenied("Source access changed. Start a new conversation with your current permissions.")
    if len(pins.keys() | current.keys()) > 100:
        raise PermissionDenied("Start a new conversation; this source history is too large to authorize.")
    from .authoring_access import remember
    remember(toolbox, [{"id": "grant:" + key, "policy": value} for key, value in current.items()])
    pins.update(current)


_REPORT_READS = {"list_reports", "get_report_details", "query_report_data",
                 "list_metrics", "get_metric_definition", "query_metric"}
_PG_READS = {"describe_source", "query_source", "compare_source_periods"}
_OTHER_READS = _REPORT_READS | (SOURCE_NAMES - _PG_READS)


_REPORT_EXCLUSION = re.compile(
    r"\b(?:without|ignore|avoid|do not use|don['’]t use|instead of) "
    r"(?:the |a |any |existing |these )?(?:reports?|dashboards?)\b", re.I,
)
_REPORT_NOUN = re.compile(r"\b(?:reports?|dashboards?)\b", re.I)
_NEW_REPORT = re.compile(
    r"\b(?:make|create|build|generate|draft|prepare|design|write|give me)\b"
    r"[^.!?;]{0,80}?\b(?:report|dashboard)\b|\b(?:a|new) (?:report|dashboard) (?:on|of|for|about)\b", re.I)
_REPORT_FOLLOWUP = re.compile(
    r"\b(?:it|its|them|those|instead)\b|\b(?:this|that|same) (?:one|view|table|chart|result|breakdown)\b|"
    r"\b(?:this|that)\s*(?:[.?!]|$)|\b(?:this|that) (?:into|a)\b|"
    r"^(?:and |what about |how about |split |break (?:down|out) |add |remove |filter |group |sort )", re.I)
_REPORT_CONFIRMATION = re.compile(
    r"(?:yes|yeah|sure|okay|ok)(?:[,.!]?\s+(?:good idea|please|go ahead|do that|that works))?[.!]?", re.I)
_SEPARATE_REPORT = re.compile(
    r"^(?:(?:please|can you|could you|explicitly)\s+)*(?:create|make|build|generate|draft|start)\s+"
    r"(?:me\s+)?(?:a\s+)?(?:(?:another|separate(?:\s+new)?|new(?:\s+separate)?)\s+"
    r"(?:private\s+)?(?:report|dashboard|copy)|copy)(?=\s*(?:[.?!,;:]|$)"
    r"|\s+(?:about|based on|called|for|from|instead|on|using|with|snapshot|copy|of|titled)\b)", re.I)
_COPY_REPORT = re.compile(
    r"^(?:(?:please|can you|could you)\s+)*(?:copy|duplicate) (?:this|that|the|my) "
    r"(?:(?:private|report) )?(?:report|dashboard|draft)(?=\s*(?:[.?!,;:]|$)"
    r"|\s+(?:as|called|exactly|titled|with)\b)", re.I)
_PRIVATE_EDIT = re.compile(
    r"^(?:(?:please|can you|could you)\s+|(?:ok(?:ay)?|yes)[,.!]?\s+)*"
    r"(?:add|remove|change|edit|rename|replace|move|split|break down|reorder|stack|"
    r"filter|group|sort|make (?:it|(?:the|this|that) (?:chart|report|dashboard)))\b", re.I)
_CHART_CHANGE = re.compile(r"\b(?:horizontal|vertical|stacked)\b", re.I)


def _private_edit_route(toolbox, text, refs, active_report):
    """Return a trusted work identifier or require explicit draft selection."""
    state = toolbox.session.state
    text = re.sub(r"^[^:\n]{1,200} ·\s*[^:\n]{1,200}:\s*", "", text)
    if _SEPARATE_REPORT.match(text) or _COPY_REPORT.match(text):
        return None, False
    if active_report:
        return active_report["work_id"], False
    selected = {ref["work_id"] for ref in refs if ref["kind"] == "work"
                and ref.get("output_kind") == "report" and ref.get("work_id")}
    if selected:
        return (next(iter(selected)), False) if len(selected) == 1 else (None, True)
    if refs:
        return None, False

    transcript = state.get("transcript", [])
    turn_start = state.get("_turn_start")
    if not isinstance(turn_start, int):
        turn_start = (state.get("_answer_review") or {}).get("start", 0)
    entries = transcript[max(turn_start, len(transcript) - 200):]
    start = next((i for i in range(len(entries) - 1, -1, -1) if entries[i].get("role") == "user"), len(entries))
    recent = set()
    for entry in entries[start:]:
        if entry.get("role") != "tool":
            continue
        if (entry.get("name") == "run_private_source"
                and (entry.get("private_result") or {}).get("kind") == "report"
                and entry["private_result"].get("work")):
            recent.add(entry["private_result"]["work"])
        elif ((entry.get("private_draft") or {}).get("kind") == "report"
                and entry["private_draft"].get("work")):
            recent.add(entry["private_draft"]["work"])
    previous = state.get("_private_edit_work_id")
    ambiguous = state.get("_private_edit_needs_target", False)
    edit = bool(_PRIVATE_EDIT.match(text) or _CHART_CHANGE.search(text) and not _NEW_REPORT.search(text))
    if not (edit or _REPORT_CONFIRMATION.fullmatch(text)):
        return None, False
    if len(recent) == 1:
        return next(iter(recent)), False
    if len(recent) > 1 or ambiguous:
        return None, True
    if previous:
        return previous, False
    if edit:
        from .work_models import PrivateWork
        work_ids = list(
            PrivateWork.objects.filter(
                session=toolbox.session, studio=toolbox.studio, org_id=toolbox.studio.org_id,
                user=toolbox.actor, revisions__source_kind="report",
            ).distinct().values_list("pk", flat=True)[:2]
        )
        if len(work_ids) == 1:
            return str(work_ids[0]), False
        return None, len(work_ids) > 1
    return None, False


def excludes_reports(text):
    return bool(_REPORT_EXCLUSION.search(text))


def workspace_route(toolbox, message, refs, *, active_report=None):
    """Select the turn's data tools before prompt assembly; resume its saved choice."""
    if not available(toolbox):
        return
    from .workspace_knowledge import workspace_questions

    state = toolbox.session.state
    toolbox.workspace_question, toolbox.workspace_clarification_question = workspace_questions(
        state.get("transcript", []), message, reply_to=getattr(toolbox, "reply_target", None),
    )
    if message is not None:
        text = message.strip()
        previous = state.get("_workspace_report_turn")
        clarification_followup = (
            previous is True and not refs and bool(toolbox.workspace_clarification_question)
        )
        if previous is None:
            # Conversations predating this switch can still continue an accepted report answer.
            review = state.get("_answer_review") or {}
            ids = {ref.get("tool_result_id") for ref in review.get("evidence", [])}
            previous = review.get("status") == "accepted" and any(
                entry.get("role") == "tool" and entry.get("tool_use_id") in ids
                and (entry.get("provenance") or {}).get("kind") in {"report_query", "metric_query"}
                for entry in state.get("transcript", [])[-200:])
        followup = bool(previous and (_REPORT_FOLLOWUP.search(text) or _REPORT_CONFIRMATION.fullmatch(text)))
        target, needs_target = _private_edit_route(toolbox, text, refs, active_report)
        state["_private_edit_work_id"] = target
        state["_private_edit_needs_target"] = needs_target
        source_requested = excludes_reports(text) or re.search(
            r"\b(?:from|using|use|query|check) (?:the |our |a )?(?:database|warehouse|data sources?|connected source)\b",
            text, re.I,
        )
        report_ref = any(ref["kind"] == "report" or
                         ref["kind"] == "work" and ref.get("output_kind") == "report" for ref in refs)
        if source_requested:
            use_report = False
        elif report_ref or target or needs_target or clarification_followup:
            use_report = True
        elif _NEW_REPORT.search(text):
            # Creation uses source data unless an existing report is its input.
            use_report = bool(followup and not refs or re.search(
                r"\b(?:from|using|based on)\b.*\b(?:report|dashboard)\b", text, re.I)
                or _named_report(toolbox, text))
        elif _REPORT_NOUN.search(text):
            use_report = True
        else:
            use_report = bool(followup and not refs) or _named_report(toolbox, text)
        state["_workspace_report_turn"] = use_report
    toolbox.private_edit_work_id = state.get("_private_edit_work_id")
    toolbox.active_report = active_report
    toolbox.private_edit_needs_target = state.get("_private_edit_needs_target", False)
    toolbox.workspace_source_first = not state.get("_workspace_report_turn", False)


def _named_report(toolbox, text):
    # Match a quoted or referenced title/slug. Do not treat arbitrary mentions
    # of business terms in a question as requests to use their namesake reports.
    from django.db.models import Q
    from django.db.models.functions import Lower
    from .context_refs import _reports
    quoted = re.findall(r"""["`“]([^"`”]{1,200})["`”]""", text)
    match = re.search(r"\b(?:from|using|open|show me|look at|in|according to) (?:the )?([^?!,;]{1,200})", text, re.I)
    titles = {part.lower() for part in quoted[:8]}
    bare = text.strip(" .?!")
    if "-" in bare or (" " in bare and not text.endswith("?")):
        titles.add(bare.lower())
    if match:
        parts = match[1].strip(" .?!").lower().split()[:16]
        titles.update(" ".join(parts[:end]) for end in range(1, len(parts) + 1))
    titles = {title for title in titles if 0 < len(title) <= 200}
    if not titles:
        return False
    return _reports(toolbox.studio, toolbox.actor, toolbox.session).alias(
        title=Lower("name"), report_slug=Lower("slug")).filter(Q(title__in=titles) | Q(report_slug__in=titles)).exists()


def route_attached_source(toolbox, review):
    source_id = getattr(toolbox, "attached_source_id", None)
    if source_id and available(toolbox) and getattr(toolbox, "workspace_source_first", True):
        from .source_access import resolve_grant
        grant = resolve_grant(toolbox.studio, toolbox.actor, source_id, session=toolbox.session)
        if grant.datasource.type in SQL_SOURCE_TYPES:
            review["routed_source_id"] = grant.pk


def routed_schemas(tools, review):
    source_id = review.get("routed_source_id")
    if not source_id:
        return tools
    schemas = []
    for tool in tools:
        name = tool["name"]
        if name in _OTHER_READS:
            continue
        if name in _PG_READS:
            schema = tool["input_schema"]
            props = schema["properties"]
            tool = dict(tool, input_schema=dict(schema, properties={
                **props, "source_id": dict(props["source_id"], enum=[source_id])}))
        schemas.append(tool)
    return schemas


def route_read(toolbox, name, args):
    if not available(toolbox):
        return
    review = toolbox.session.state.get("_answer_review")
    if review is None or name not in (_OTHER_READS | _PG_READS):
        return
    source_id = review.get("routed_source_id")
    if source_id:
        if name in _PG_READS and args.get("source_id") == source_id:
            return
        from .source_access import resolve_grant
        resolve_grant(toolbox.studio, toolbox.actor, source_id, session=toolbox.session)
    else:
        if not getattr(toolbox, "grounded_chat_enabled", False):
            return
        slug = args.get("slug")
        if name not in _REPORT_READS or not isinstance(slug, str) or not slug or getattr(toolbox, "context_refs", None):
            return
        from apps.core.report_access import can_view_report
        from apps.reports.models import Report
        report = Report.objects.filter(studio=toolbox.studio, slug=slug, present_in_scan=True).first()
        if report and can_view_report(toolbox.actor, report):
            return
        try:
            matches = list(grants_for(toolbox.studio, toolbox.actor, session=toolbox.session)
                           .filter(datasource__type__in=SQL_SOURCE_TYPES, datasource__name__iexact=slug)[:2])
        except PermissionDenied:
            return
        if len(matches) != 1:
            return
        from .source_access import validate_grant
        try:
            grant = validate_grant(matches[0])
        except PermissionDenied:
            return
        remember_grants(toolbox, [grant])
        source_id = review["routed_source_id"] = grant.pk
        toolbox.provenance = {"kind": "source_route", "source_id": source_id}
    return (f"Error: This question uses SQL source_id={source_id}. "
            "Use describe_source to inspect its tables and query_source to read them.")


def status_url(studio, session, query_id):
    return reverse("studio-assistant-source-query", kwargs={
        "org_slug": studio.org.slug, "studio_slug": studio.slug,
        "session_id": session.pk, "query_id": query_id})


def evidence(job, payload):
    result = payload.get("result")
    if not result or job.kind == "describe":
        return None
    total_rows = result.get("total_rows")
    if type(total_rows) is not int:
        total_rows = len(result["rows"])
    return {"schema_version": 1, "status": "answered", "policy_revision": job.policy_fingerprint, "kind": "source_query", "query_id": str(job.pk), "source_id": job.grant_id,
            "assurance": "Exploratory query", "source_name": job.grant.datasource.name, "query": result["query"],
            "executed_at": result["executed_at"], "columns": result["columns"],
            "rows": result["rows"], "truncated": result["truncated"],
            "preview_truncated": bool(result.get("preview_truncated", False)),
            "rows_returned": total_rows}


def result_for(toolbox, job):
    payload = source_queries.public_result(job, actor=toolbox.actor, studio=toolbox.studio, session=toolbox.session)
    payload["status_url"] = status_url(toolbox.studio, toolbox.session, payload["id"])
    toolbox.provenance = evidence(job, payload)
    if payload.get("result"):
        from .authoring_access import remember
        remember(toolbox, [{"id": "grant:" + str(job.grant_id), "policy": job.policy_fingerprint}])
        toolbox.session.state.setdefault("_source_policies", {})[str(job.grant_id)] = job.policy_fingerprint
    return payload


_SIMPLE_LOOKUP = re.compile(r"(?:what (?:is|was|are|were)|how (?:much|many)) ([^,.!?;\n]+) from (.+)", re.I)
_OTHER_INTENT = re.compile(
    r"\b(?:and|or|if|unless|whether|when|compare|versus|instead|also|either|assuming|provided|before|after|then|"
    r"access|permissions?|approv\w*|grant\w*|request\w*|configur\w*)\b", re.I,
)


def restricted_lookup_reply(state, entry, result):
    """Use a checked card to finish a simple lookup of the exact named source."""
    if entry["name"] != "suggest_source_access_request" or entry.get("is_error"):
        return None
    card = entry.get("source_access_card")
    if not card:
        return None
    name = card.get("datasource_name")
    if not name or entry["input"].get("datasource_name", "").strip() != name:
        return None
    start = state.get("_turn_start")
    if not isinstance(start, int):
        start = (state.get("_answer_review") or {}).get("start", 0)
    history = state["transcript"][start:]
    user = history[0] if history else {}
    question = user.get("content")
    if user.get("role") != "user" or not isinstance(question, str):
        return None
    for previous in history[:-1]:
        if previous.get("role") != "tool" or previous.get("_internal"):
            continue
        if previous.get("name") == "list_data_sources":
            continue
        if (previous.get("name") in {"describe_source", "query_source", "fetch_api_source", "read_tabular_source"}
                and previous.get("is_error") is True and not previous.get("provenance")
                and not previous.get("source_access_card")):
            continue
        return None
    lookup = _SIMPLE_LOOKUP.fullmatch(question.strip().removesuffix("?").rstrip())
    if not lookup or lookup[2].casefold() != name.casefold() or _OTHER_INTENT.search(lookup[1]):
        return None
    try:
        offered = json.loads(result)
    except ValueError:
        return None
    if not isinstance(offered, dict) or offered.get("offered") is not True:
        return None
    if any(offered.get(key) != card.get(key) for key in ("datasource_name", "approver_role", "request_status")):
        return None

    approver = {"organization_admin": "an organization administrator",
                "studio_admin": "a studio administrator"}.get(card.get("approver_role"))
    status = card.get("request_status")
    if not approver:
        return None
    if status == "pending" and card.get("pending_request_id"):
        return f"I don’t have read access to that source. The card shows your pending request for {approver} to review."
    if status == "none" and card.get("configure_url"):
        return "I don’t have read access to that source. Use Configure AI access on the card to grant access explicitly."
    if status == "none" and card.get("request_url"):
        return f"I don’t have read access to that source. Use the card to request access from {approver}."
    return None


def execute(toolbox, name, args):
    if not available(toolbox):
        return "Error: Start a studio conversation to use your authorized data sources."
    try:
        if name == "list_data_sources":
            search = str(args.get("search") or "")[:100]
            grants = list(grants_for(toolbox.studio, toolbox.actor, session=toolbox.session)
                          .filter(datasource__name__icontains=search)[:26])
            from django.core.exceptions import ValidationError
            from apps.assistant.source_access import resolved_fields, validate_grant
            from apps.assistant.source_models import TABULAR_TYPES
            from trellum.data.assistant_http_api import parse_bool, parse_post_paths
            import os
            sources_out = []
            valid_grants = []
            for g in grants:
                try:
                    validate_grant(g)
                except (PermissionDenied, ValidationError):
                    continue
                fields = resolved_fields(g.datasource, toolbox.studio)
                if g.datasource.type in SQL_SOURCE_TYPES:
                    valid_grants.append(g)
                    if len(sources_out) < 25:
                        sources_out.append({
                            "source_id": g.pk,
                            "name": g.datasource.name,
                            "type": g.datasource.type,
                            "description": g.datasource.description or "",
                        })
                elif g.datasource.type == "http_api":
                    valid_grants.append(g)
                    if len(sources_out) < 25:
                        allow_post_flag = parse_bool(fields.get("allow_post"), default=False)
                        entry = {
                            "source_id": g.pk,
                            "name": g.datasource.name,
                            "type": "http_api",
                            "base_url": str(fields.get("base_url") or ""),
                            "allow_post": allow_post_flag,
                            "description": g.datasource.description or "",
                        }
                        if allow_post_flag:
                            entry["allowed_post_paths"] = parse_post_paths(fields.get("allowed_post_paths"))
                        sources_out.append(entry)
                elif g.datasource.type in TABULAR_TYPES:
                    valid_grants.append(g)
                    if len(sources_out) < 25:
                        entry = {
                            "source_id": g.pk,
                            "name": g.datasource.name,
                            "type": g.datasource.type,
                            "description": g.datasource.description or "",
                        }
                        raw_path = str(fields.get("path") or "").strip()
                        if g.datasource.type in ("file", "onedrive") and raw_path:
                            entry["file_name"] = os.path.basename(raw_path)
                        sources_out.append(entry)
            authorized_ds_ids = None if len(grants) > 25 else {g.datasource_id for g in valid_grants}
            restricted, restricted_truncated = discoverable_restricted_sources(
                toolbox.studio, toolbox.actor, session=toolbox.session,
                search=search, authorized_ds_ids=authorized_ds_ids, limit=25,
            )
            payload = {
                "sources": sources_out,
                "truncated": len(valid_grants) > 25,
                "restricted_sources": restricted,
                "restricted_truncated": restricted_truncated,
            }
            if len(json.dumps(payload).encode()) > 65536:
                return "Error: Source metadata exceeds the discovery limit; narrow the source grants."
            remember_grants(toolbox, valid_grants[:25])
            if not search:
                toolbox.discovered_source_names = [(s["type"], s["name"]) for s in sources_out]
            return json.dumps(payload)
        if name == "suggest_source_access_request":
            datasource_name = str(args.get("datasource_name") or "").strip()
            if not datasource_name:
                return "Error: No restricted data source with that name is available to request."
            restricted, _ = discoverable_restricted_sources(
                toolbox.studio, toolbox.actor, session=toolbox.session,
                exact_name=datasource_name, limit=5,
            )
            item = next((r for r in restricted if r["name"] == datasource_name), None)
            if item is None:
                return "Error: No restricted data source with that name is available to request."
            reason = " ".join(str(args.get("reason") or "").split())[:500]
            request_url = reverse("studio-assistant-source-access-requests", kwargs={
                "org_slug": toolbox.studio.org.slug, "studio_slug": toolbox.studio.slug,
            })
            cancel_url = (
                reverse("studio-assistant-source-access-request-cancel", kwargs={
                    "org_slug": toolbox.studio.org.slug, "studio_slug": toolbox.studio.slug,
                    "request_id": item["pending_request_id"],
                }) if item.get("pending_request_id") else ""
            )
            toolbox.source_access_card = {
                "datasource_name": item["name"],
                "datasource_type": item["type"],
                "scope": item["scope"],
                "description": item["description"],
                "access_status": item["access_status"],
                "approver_role": item["approver_role"],
                "request_status": item["request_status"],
                "pending_request_id": item.get("pending_request_id"),
                "suggested_reason": reason,
                "request_url": request_url,
                "configure_url": item["configure_url"],
                "cancel_url": cancel_url,
                "session_id": toolbox.session.pk,
            }
            result = {
                "offered": True,
                "datasource_name": item["name"],
                "approver_role": item["approver_role"],
                "request_status": item["request_status"],
            }
            if item["configure_url"]:
                result["guidance"] = "The user is an administrator and can use Configure AI access on the card. An explicit grant is still required."
            return json.dumps(result)
        if toolbox.session.state.get("_source_steps", 0) >= 12:
            return "Error: This question reached its source-read limit. Explain the evidence collected and ask the user to narrow the remaining question."
        if toolbox.session.state.get('_private_run_pending'):
            raise PermissionDenied('A private run continuation is outstanding.')
        key = getattr(toolbox, "source_call_id", None) or uuid.uuid4().hex
        if name == "compare_source_periods":
            if not period_comparison_available(toolbox):
                raise PermissionDenied("This source comparison is unavailable in this conversation.")
            from .source_access import resolve_grant
            grant = resolve_grant(toolbox.studio, toolbox.actor, args.get("source_id"), session=toolbox.session)
            if grant.datasource.type != "postgres":
                return "Error: The fixed period-comparison tool supports PostgreSQL. Use query_source with this connection's SQL dialect to compare periods."
            from .source_periods import comparison_sql
            admit_kind, admit_sql = "query", comparison_sql(args)
        elif name == "fetch_api_source":
            spec = {"method": args.get("method") or "GET", "path": args.get("path"), "query": args.get("query") or {}}
            if args.get("body") is not None:
                spec["body"] = args["body"]
            if args.get("json_path"):
                spec["json_path"] = args["json_path"]
            admit_kind, admit_sql = "api", json.dumps(spec, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        elif name == "read_tabular_source":
            spec = {}
            if args.get("sheet") is not None:
                spec["sheet"] = args["sheet"]
            if args.get("columns") is not None:
                spec["columns"] = args["columns"]
            if args.get("limit") is not None:
                spec["limit"] = args["limit"]
            if args.get("offset") is not None:
                spec["offset"] = args["offset"]
            admit_kind, admit_sql = "tabular", json.dumps(spec, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        else:
            admit_kind = "describe" if name == "describe_source" else "query"
            admit_sql = args.get("sql", "")
        day_lookup = None
        if name == "query_source" and "day_lookup" in args:
            day_lookup = args["day_lookup"]
            if not isinstance(day_lookup, dict) or "sql" in args:
                raise source_queries.QueryAdmissionError("Provide either day_lookup or sql.")
        job, created = source_queries.admit(
            studio=toolbox.studio, actor=toolbox.actor, session=toolbox.session,
            grant_id=args.get("source_id"), kind=admit_kind,
            sql=admit_sql, search=args.get("search") if name == "describe_source" else None,
            day_lookup=day_lookup,
            idempotency_key=key)
        if created:
            toolbox.session.state["_source_steps"] = toolbox.session.state.get("_source_steps", 0) + 1
        payload = result_for(toolbox, job)
        if payload["state"] in ("accepted", "running"):
            toolbox.source_pending = str(job.pk)
        return json.dumps(payload)
    except PermissionDenied as exc:
        return "Error: " + str(exc)
    except source_queries.PendingLimitReached:
        return "Error: A source read is already queued or running. Wait for its result before submitting another."
    except source_queries.QueryAdmissionError as exc:
        return "Error: " + (str(exc) or "Invalid source read request.")
    except ValueError as exc:
        if name in ("fetch_api_source", "read_tabular_source", "compare_source_periods"):
            return "Error: " + (str(exc) or "Invalid source read request.")
        return ("Error: This source query is not supported. Qualify every table as schema.table "
                "(for example main.table_name in SQLite) using the exact names from describe_source, "
                "and use one read-only SELECT/CTE in the source dialect. Standard SQL aggregations "
                "like SUM, COUNT, AVG, MIN, and MAX are allowed; only JSON/array aggregators "
                "(jsonb_agg, json_agg, array_agg, string_agg) and JSON/array types are disallowed.")
    except Exception:
        return "Error: Source reads are temporarily unavailable."


def check_history(session, *, actor, studio):
    """Revoked source evidence must not be replayed to a model or browser."""
    from .private_results import check_history as check_results
    check_results(session, actor=actor, studio=studio)
    context = session.authoring_context
    if context:
        from .authoring_access import authorize
        authorize(context.get("pins", []), studio=studio, actor=actor, session=session)
    reports = (session.state or {}).get("_metric_reports", [])
    if reports and not (context and not context.get("blocked")):
        from apps.assistant.tools import AssistantToolbox
        if not isinstance(reports, list) or len(reports) > 100:
            raise PermissionDenied("Start a new conversation; this metric history is too large to authorize.")
        box = AssistantToolbox(studio, actor=actor, session=session, scope=session.scope, report=session.report)
        if any(box._access_error(slug) for slug in reports):
            raise PermissionDenied("Report access changed. Start a new conversation with your current permissions.")
    policies = (session.state or {}).get("_source_policies", {})
    if len(policies) > 100:
        raise PermissionDenied("Start a new conversation; this source history is too large to authorize.")
    if policies:
        from .authoring_access import authorize
        authorize([{"id": "grant:" + str(key), "policy": value} for key, value in policies.items()],
                  studio=studio, actor=actor, session=session, limit=100)


def resume(session, *, actor, studio, query_id):
    """Replace the pending tool response; never append a synthetic user message."""
    from apps.assistant.models import SourceQuery

    pending = (session.state or {}).get("_source_pending")
    if not pending or pending.get("id") != str(query_id):
        raise ValueError("This conversation is not waiting for that source read.")
    job = SourceQuery.objects.get(pk=query_id, session=session, user=actor, studio=studio)
    payload = source_queries.public_result(job, actor=actor, studio=studio, session=session)
    if payload["state"] in SourceQuery.ACTIVE_STATES:
        return False
    if payload["state"] in (SourceQuery.FAILED, SourceQuery.UNCONFIRMED) and "guidance" not in payload:
        msg_lower = str(payload.get("message") or "").lower()
        timed_out = "deadline" in msg_lower or "timed out" in msg_lower or "timeout" in msg_lower
        if job.kind == SourceQuery.DESCRIBE:
            payload["guidance"] = (
                "Schema discovery did not complete. Retry describe_source with a narrower single keyword "
                "or specific qualified relation name, or inspect workspace documentation before querying."
            )
        elif job.kind == SourceQuery.QUERY and timed_out:
            state = session.state or {}
            start = state.get("_turn_start")
            if not isinstance(start, int):
                review = state.get("_answer_review") or {}
                start = review.get("start") if isinstance(review.get("start"), int) else 0
            has_prior_data = any(
                e.get("role") == "tool"
                and e.get("name") in {"query_source", "compare_source_periods", "fetch_api_source", "read_tabular_source"}
                and isinstance(e.get("provenance"), dict)
                and e["provenance"].get("status") == "answered"
                for e in (session.transcript or [])[max(0, start):]
            )
            if has_prior_data:
                payload["guidance"] = (
                    "This follow-up query timed out. Earlier query results in this turn already contain data; "
                    "deliver the available figures promptly in your reply and clearly note that this additional "
                    "calculation timed out. Do not repeat the timed-out query."
                )
            else:
                payload["guidance"] = (
                    "The query timed out. Narrow the date range, filters, or grouping before retrying once, "
                    "or explain the timeout clearly to the user."
                )
    prov = evidence(job, payload)
    if payload.get("result"):
        from .authoring_access import remember
        from .tools import AssistantToolbox
        box = AssistantToolbox(studio, actor=actor, session=session)
        remember(box, [{"id": "grant:" + str(job.grant_id), "policy": job.policy_fingerprint}])
        session.state.setdefault("_source_policies", {})[str(job.grant_id)] = job.policy_fingerprint
    for entry in reversed(session.transcript):
        if entry.get("role") == "tool" and entry.get("tool_use_id") == pending["tool_use_id"]:
            entry["result"] = '<data source="source-query">' + json.dumps(payload) + "</data>"
            entry["provenance"] = prov
            entry["is_error"] = payload["state"] != SourceQuery.SUCCEEDED
            if prov and entry.get("name") == "query_source":
                session.state["_observed_resumed_source"] = entry["tool_use_id"]
            break
    else:
        raise ValueError("The pending source response is unavailable.")
    if pending.get("present") is True and job.kind == SourceQuery.QUERY and prov:
        if isinstance(session.state.get("_answer_review"), dict):
            session.state["_answer_review"]["present_source"] = {"job": str(job.pk), "call": pending["tool_use_id"]}
        session.state["_present_resumed_source"] = pending["tool_use_id"]
    session.state.pop("_source_pending", None)
    return True
