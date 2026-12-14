"""Portal-only tool projections for the opt-in single-query answer path."""
import re

from . import answer_review, source_reconciliation

QUERIES = {"query_report_data", "query_metric"}
INSTRUCTION = (
    "Use the selected source or the team's documented source for this question. "
    "For a SQL connection, pass its numeric source_id to describe_source for schema or "
    "query_source for SQL in the connection's dialect. For Vertica, narrow schema discovery with a "
    "relation or column keyword in describe_source search. Call source reads alone and wait for the results. "
    "Use direct source presentation only for an explicit table or raw data request. "
    "When compare_source_periods is offered, use it for adjacent equal-day sums. "
    "For a built report or a metric bound to one, use the report catalog slug and dataset with the "
    "corresponding query tool. Call it alone and mark the final report query for presentation using its schema. "
    "Use intermediate reads while exploring or building a draft. Ask about material ambiguity before querying. "
    "Table mode requires a query from this question. For a follow-up that the earlier evidence answers, "
    "use submit_answer mode analysis with the exact result ID, evidence hash and cell claims. "
    "Run a fresh authorized query if the earlier evidence does not answer the requested scope or you need a table."
)
EXISTING_RESULT = (
    "One current query result is available. To show its observed cells, call submit_answer alone with "
    '{"mode":"table"}. Trellum supplies the actual columns, rows and recorded execution details. SQL rows are exploratory. '
    "Omit text, captions, context, result IDs, columns and chart fields from this observed-table submission. "
    "If this was a probe, inspect its returned cells, then run the remaining calculation with a final query. "
    "Clarify unresolved ambiguity, or use analysis for a supported interpretation."
)
# A request for figures alone does not specify how to present them.
_TABLE_REQUEST = re.compile(
    r"\b(?:as|in) (?:a |the )?(?:(?:reviewed |compact |daily )?table|tabular form|csv)\b|"
    r"\b(?:tabulate|table only|just the table)\b|"
    r"\b(?:show|give|return|display|list|provide|output) (?:me )?(?:(?:the|a|only|just) )*"
    r"(?:(?:reviewed |compact |daily )?tables?|raw (?:data|(?:query )?results|rows|output)|"
    r"(?:query |result )?rows|(?:query )?results|data)\b", re.I)
_NARRATIVE_REQUEST = re.compile(
    r"\b(?:summar(?:y|ize|ise)|overview|narrative|briefing|recommend(?:ation|ations)?|investigate|"
    r"interpret(?:ation)?|no (?:reviewed |compact |daily )?tables?|"
    r"without (?:a )?(?:(?:reviewed |compact |daily )?table|csv)|"
    r"(?:don't|do not) (?:show|use|return|give|include) (?:me )?(?:a |the )?(?:reviewed |compact |daily )?table)\b", re.I)

# An explicit request for a table can still require an explanation.
_INTERPRETATION = re.compile(
    r"\b(?:why|caus(?:e|es|ed|al|ality)|attribut(?:e|ed|ion)|driv(?:er|ers|ing)|drove|hypothetical|"
    r"explain(?:s|ed)?|explanation|assum(?:e|es|ing|ption|ptions)|what if|counterfactual|"
    r"what (?:data|evidence) (?:would|is|do)|what can we (?:actually )?verify)\b", re.I)
_SHEET = re.compile(r"\b(?:spreadsheets?|sheets?|csv|workbooks?)\b", re.I)
_DATABASE = re.compile(r"\b(?:warehouse|postgres(?:ql)?|vertica|database)\b", re.I)
_CONNECTOR = re.compile(r"\b(?:and|with|against|versus|vs|plus|compare)\b", re.I)


def response_requirements(state, authorized_sources=()):
    """Return whether the source reply needs prose, both inputs, or interpretation."""
    from .source_models import SQL_SOURCE_TYPES, TABULAR_TYPES
    from .source_tools import _NEW_REPORT

    if not isinstance(state, dict) or not isinstance(state.get("_answer_review"), dict):
        return True, False, False
    entries = state.get("transcript")
    start = state["_answer_review"].get("start")
    if not isinstance(entries, list) or type(start) is not int or not 0 <= start < len(entries):
        return True, False, False
    entry = entries[start]
    if not isinstance(entry, dict) or entry.get("role") != "user" or not isinstance(entry.get("content"), str):
        return True, False, False
    prompt = entry["content"]
    sheet = list(_SHEET.finditer(prompt))
    database = list(_DATABASE.finditer(prompt))
    for kind, name in authorized_sources:
        if not name or (kind not in SQL_SOURCE_TYPES and kind not in TABULAR_TYPES):
            continue
        words = re.split(r"[_\s-]+", name)
        pattern = r"(?<!\w)" + r"[_\s-]+".join(re.escape(word) for word in words) + r"(?!\w)"
        matches = re.finditer(pattern, prompt, re.I)
        (database if kind in SQL_SOURCE_TYPES else sheet).extend(matches)
    # A statement about a spreadsheet alone must never require a database.
    mixed = False
    if sheet and database:
        before_database = prompt[min(m.end() for m in sheet):max(m.start() for m in database)]
        before_sheet = prompt[min(m.end() for m in database):max(m.start() for m in sheet)]
        mixed = bool(_CONNECTOR.search(before_database) or _CONNECTOR.search(before_sheet))
    interpret = bool(_INTERPRETATION.search(prompt))
    explicit_table = _TABLE_REQUEST.search(prompt) and not _NEW_REPORT.search(prompt)
    return interpret or bool(_NARRATIVE_REQUEST.search(prompt)) or not explicit_table, mixed, interpret


NARRATIVE = (
    "Use each source read as evidence. Answer the main question first in concise plain language, then give "
    "the key evidence, including the periods, values and change for a comparison. For a written data answer, "
    "use submit_answer mode analysis with cell claims for figures and dates returned by SQL, and derived_claims "
    "(op: diff, pct_change, ratio) for changes between claimed numeric cells rather than running an extra query. "
    "For a numeric percentage cell, use phrasing such as 'a percentage change of {{claim_id}}'. "
    "Include only a compact supporting table if helpful. Keep detailed check notes in the structured review fields."
)
INTERPRETATION = (
    "This question requests interpretation. Every data read is intermediate. Finish with submit_answer mode "
    "analysis, addressing every requested explanation, assumption or unavailable cause. Keep observations "
    "separate from hypotheses and identify evidence needed to test them. Use clarification or limitation if necessary."
)
BOTH_SOURCES = (
    "The question asks about both a database and a sheet. Read both authorized sources before answering. "
    "If one is inaccessible, use limitation and identify the missing input. Never infer one source from the other."
)

def submission_issue(state, mode, narrative, mixed, interpret):
    if interpret and mode in {"table", "reconcile"}:
        return INTERPRETATION
    if narrative and mode in {"table", "reconcile"}:
        return NARRATIVE
    if mixed and mode in {"analysis", "table"}:
        entries = state["transcript"][state["_answer_review"]["start"]:]
        reads = {e.get("name") for e in entries if (e.get("provenance") or {}).get("status") == "answered"}
        if not (reads & {"query_source", "compare_source_periods"} and "read_tabular_source" in reads):
            return BOTH_SOURCES
        if mode == "table":
            return "Use both reads in analysis or reconcile."
    return None


def repair_schema(*, can_present=False, can_bind_compact=False, can_analyze=False):
    """Offer one correction using the evidence already gathered."""
    spec = answer_review.TABLE_SCHEMA["input_schema"]
    ordinary = answer_review.SCHEMA["input_schema"]["properties"]
    modes = ["clarification", "limitation"]
    fields = {key: ordinary[key] for key in ("text", "questions", "clarify")}
    if can_present:
        modes.append("table")
        description = EXISTING_RESULT
    elif can_bind_compact:
        modes.append("table")
        fields.update({key: value for key, value in spec["properties"].items() if key != "mode"})
        description = answer_review.TABLE_SCHEMA["description"]
    elif can_analyze:
        modes.append("analysis")
        fields.update({key: ordinary[key] for key in ("interpretation", "intended", "checks", "claims", "derived_claims", "charts")})
        description = (
            "Table mode requires a query from this question. In this correction use analysis if earlier evidence "
            "answers the follow-up. Cite the exact tool_result_id and evidence_hash in intended, checks and claims. "
            "Use {{claim_id}} for each value and {{context:claim_id:field}} for available metadata in text."
        )
    else:
        description = "Table mode requires a query from this question."
    fields["mode"] = {"type": "string", "enum": modes}
    return dict(answer_review.TABLE_SCHEMA, input_schema=dict(spec, properties=fields, required=["mode"]),
                description=description + " Call submit_answer alone. Use clarification or limitation only if a material input is missing. " +
                answer_review.REPORT_CLARIFICATION)


def schemas(tools, *, has_evidence, can_present=False, can_bind_compact=False, source_first=False,
            explicit_report=False, reconcile=False, direct_answer=True, source_table=True):
    """Offer direct presentation only on existing authorized query tools."""
    compact = answer_review.TABLE_SCHEMA["input_schema"]["properties"]
    submit = answer_review.SCHEMA
    spec = submit["input_schema"]
    if has_evidence:
        combined = dict(spec["properties"])
        description = submit["description"]
        if direct_answer and (can_present or can_bind_compact):
            combined["mode"] = {"type": "string", "enum": [*spec["properties"]["mode"]["enum"], "table"]}
            if can_present:
                description = EXISTING_RESULT + " " + description
            else:
                combined.update({key: value for key, value in compact.items() if key != "mode"})
                description = answer_review.TABLE_SCHEMA["description"] + " " + description
    else:
        combined = {name: spec["properties"][name] for name in ("text", "questions", "clarify", "proposal_id")}
        combined["mode"] = {"type": "string", "enum": ["clarification", "help", "greeting", "limitation", "action"]}
        description = ("Finish an ordinary reply or ask for clarification. Call this tool alone. "
                       "Use a data query for answers containing figures. Additional answer formats "
                       "become available after a successful query. " + answer_review.REPORT_CLARIFICATION)
    presentation = {
        "type": "object",
        "description": "Deliver this query as the final answer when called alone.",
        "properties": {"columns": compact["columns"], "chart": compact["chart"]},
        "required": ["columns"],
        "additionalProperties": False,
    }
    if reconcile:
        combined["mode"] = {**combined["mode"], "enum": [*combined["mode"]["enum"], "reconcile"]}
        combined.update(actual=source_reconciliation.INPUT, target=source_reconciliation.INPUT)
        description = source_reconciliation.SUBMISSION_INSTRUCTION + " For other modes: " + description
    projected = []
    for tool in tools:
        if tool["name"] == "query_source":
            query = tool["input_schema"]
            source_present = {"type": "object", "properties": {}, "additionalProperties": False,
                              "description": "Deliver all returned columns as exploratory PostgreSQL results."}
            if source_first or not source_table:
                presentation_help = (
                    "Call alone with present=true to display these rows for an explicit table or raw data request. "
                    "Use present=false for a probe or a read needed to build a report."
                    if source_table else
                    "Use present=false. Wait for the result, then use its evidence in submit_answer mode analysis "
                    "or continue the requested report work."
                )
                source_present = {"type": "boolean", "description": presentation_help}
                tool = dict(tool, description=(
                    "Run one read-only SELECT or CTE using the authorized source's SQL dialect, qualified relations "
                    "and scalar columns. Inspect prior schema and probe results before querying again. "
                    "For a single-day stored Vertica measure, use day_lookup instead of sql. Two matching rows are ambiguous. "
                    "For a comparison, SELECT both date ranges and values as visible output columns, together with "
                    "the change in amount or percent. " + presentation_help + " Wait for the worker result."
                ))
                query = dict(query, required=[*query["required"], "present"])
            tool = dict(tool, input_schema=dict(query, properties={**query["properties"], "present": source_present}))
        elif tool["name"] == "compare_source_periods":
            guidance = ("Call it alone to show the comparison." if source_table else
                        "Call it alone, wait for the result, then cite its cells in submit_answer mode analysis.")
            tool = dict(tool, description=tool["description"] + " " + guidance)
        elif tool["name"] in QUERIES:
            query = tool["input_schema"]
            report_present = presentation
            if explicit_report:
                report_present = {"type": "boolean", "description":
                    "True to deliver all returned columns as the final checked table. False for an intermediate read."}
                query = dict(query, required=[*query.get("required", []), "present"])
                tool = dict(tool, description=tool["description"] +
                            " Call alone with present=true to answer directly, or present=false to explore.")
            tool = dict(tool, input_schema=dict(query, properties={**query.get("properties", {}), "present": report_present}))
        projected.append(tool)
    projected.append(dict(submit, input_schema=dict(spec, properties=combined), description=description))
    return projected


def validation_schema(tool):
    """Query inputs use their real schema. Presentation errors use the answer repair budget."""
    if tool["name"] == "query_source":
        spec = tool["input_schema"]
        return dict(tool, input_schema=dict(spec, required=[key for key in spec["required"] if key != "present"]))
    if tool["name"] not in QUERIES:
        return tool
    spec = tool["input_schema"]
    return dict(tool, input_schema=dict(spec, required=[k for k in spec.get("required", []) if k != "present"],
                                        properties={**spec["properties"], "present": {}}))


def validation_response(response, schemas):
    """Validate older {} final-read inputs against the projected boolean, preserving the transcript."""
    from .transport import TransportError
    if not isinstance(response.get("blocks"), list):
        return response
    source_boolean = any(s["name"] == "query_source"
                         and s["input_schema"]["properties"].get("present", {}).get("type") == "boolean"
                         for s in schemas)
    blocks = []
    for block in response["blocks"]:
        if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
            args = block["input"]
            if block.get("name") in QUERIES and "present" in args:
                present = args["present"]
                if not isinstance(present, bool) and not (
                        isinstance(present, dict) and isinstance(present.get("columns"), list)
                        and all(isinstance(col, str) for col in present["columns"])
                        and present.keys() <= {"columns", "chart"}):
                    raise TransportError("protocol", "Use a boolean or the declared report presentation columns.")
            if block.get("name") == "query_source" and source_boolean and args.get("present") == {}:
                block = dict(block, input=dict(args, present=True))
        blocks.append(block)
    return dict(response, blocks=blocks)
