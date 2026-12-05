"""Portal-only tool projections for the opt-in single-query answer path."""
from . import answer_review, source_reconciliation

QUERIES = {"query_report_data", "query_metric"}
INSTRUCTION = (
    "Use the selected source or the team's documented source for this question. "
    "For a PostgreSQL connection, pass its numeric source_id to describe_source for schema or "
    "query_source for SQL. Call query_source alone and mark the final SELECT for presentation using its schema. "
    "When compare_source_periods is offered, use it for adjacent equal-day sums. Call it alone to deliver the comparison. "
    "For a built report or a metric bound to one, use the report catalog slug and dataset with the "
    "corresponding query tool. Call it alone and mark the final report query for presentation using its schema. "
    "Use intermediate reads while exploring or building a draft. Ask about material ambiguity before querying. "
    "To present an existing result, use submit_answer mode table."
)
EXISTING_RESULT = (
    "One current query result is available. To show its observed cells, call submit_answer alone with "
    '{"mode":"table"}. Trellum supplies the actual columns, rows and recorded execution details. PostgreSQL rows are exploratory. '
    "If this was a probe, inspect its returned cells, then run the remaining calculation with a final query. "
    "Clarify unresolved ambiguity, or use analysis for a supported interpretation."
)
REPAIR_MODES = ["table", "clarification", "limitation"]


def repair_schema(*, can_present=False):
    """The one repair can present the existing result or explain what is missing."""
    spec = answer_review.TABLE_SCHEMA["input_schema"]
    fields = dict(spec["properties"], mode={"type": "string", "enum": REPAIR_MODES})
    ordinary = answer_review.SCHEMA["input_schema"]["properties"]
    fields.update({key: ordinary[key] for key in ("text", "questions", "clarify")})
    if can_present:
        fields = {k: fields[k] for k in ("mode", "questions", "clarify", "text")}
    return dict(answer_review.TABLE_SCHEMA, input_schema=dict(spec, properties=fields, required=["mode"]),
                description=(EXISTING_RESULT if can_present else answer_review.TABLE_SCHEMA["description"]) +
                " If its scope cannot answer the question, use clarification or limitation.")


def schemas(tools, *, has_evidence, can_present=False, source_first=False, explicit_report=False, reconcile=False):
    """Offer direct presentation only on existing authorized query tools."""
    compact = answer_review.TABLE_SCHEMA["input_schema"]["properties"]
    submit = answer_review.SCHEMA
    spec = submit["input_schema"]
    if has_evidence:
        combined = {**spec["properties"], **compact}
        combined["mode"] = {"type": "string", "enum": [*spec["properties"]["mode"]["enum"], "table"]}
        if can_present:
            combined.pop("tool_result_id")
            combined.pop("context")
        description = (EXISTING_RESULT if can_present else answer_review.TABLE_SCHEMA["description"]) + " " + submit["description"]
    else:
        combined = {name: spec["properties"][name] for name in ("text", "questions", "clarify", "proposal_id")}
        combined["mode"] = {"type": "string", "enum": ["clarification", "help", "greeting", "limitation", "action"]}
        description = ("Finish an ordinary reply or ask for clarification. Call this tool alone. "
                       "Use a data query for answers containing figures. Additional answer formats "
                       "become available after a successful query.")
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
        description = source_reconciliation.INSTRUCTION + " " + description
    projected = []
    for tool in tools:
        if tool["name"] == "query_source":
            query = tool["input_schema"]
            source_present = {"type": "object", "properties": {}, "additionalProperties": False,
                              "description": "Deliver all returned columns as exploratory PostgreSQL results."}
            if source_first:
                source_present = {"type": "boolean", "description": "True to deliver these rows as the answer. False for an intermediate read."}
                tool = dict(tool, description=(
                    "Run one read-only PostgreSQL SELECT or CTE against the authorized source, using schema-qualified "
                    "relations and scalar columns. Inspect prior schema and probe results before querying again. "
                    "For a comparison, SELECT both date ranges and values as visible output columns, together with "
                    "the change in amount or percent. Call it alone with present=true to display those rows. Use present=false for a probe "
                    "or a read needed to build a report. Wait for the worker result."
                ))
                query = dict(query, required=[*query["required"], "present"])
            tool = dict(tool, input_schema=dict(query, properties={**query["properties"], "present": source_present}))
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
