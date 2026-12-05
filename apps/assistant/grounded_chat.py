"""Portal-only tool projections for the opt-in single-query answer path."""
from . import answer_review

QUERIES = {"query_report_data", "query_metric"}
INSTRUCTION = (
    "Use the selected source or the team's documented source for this question. "
    "For a PostgreSQL connection, pass its numeric source_id to describe_source for schema or "
    "query_source for SQL. For a final SELECT, call query_source alone with present: {} to display its rows. "
    "For a built report or a metric bound to one, use the report catalog slug and dataset with the "
    "corresponding query tool. Include present.columns and optionally present.chart on a final report query. "
    "Omit present while exploring or building a draft. Ask about material ambiguity before querying. "
    "To present an existing result, use submit_answer mode table."
)
EXISTING_RESULT = (
    "One current query result is available. To show its observed cells, call submit_answer alone with "
    '{"mode":"table"}. Trellum supplies the actual columns, rows and recorded execution details. PostgreSQL rows are exploratory. '
    "Clarify if the result cannot answer the question, or use analysis for a supported interpretation."
)
REPAIR_MODES = ["table", "clarification", "limitation"]


def repair_schema(*, can_present=False):
    """The one repair can present the existing result or explain what is missing."""
    spec = answer_review.TABLE_SCHEMA["input_schema"]
    fields = dict(spec["properties"], mode={"type": "string", "enum": REPAIR_MODES})
    ordinary = answer_review.SCHEMA["input_schema"]["properties"]
    fields.update({key: ordinary[key] for key in ("text", "questions", "clarify")})
    if can_present:
        fields = {k: v for k, v in fields.items() if k not in {"context", "tool_result_id"}}
    return dict(answer_review.TABLE_SCHEMA, input_schema=dict(spec, properties=fields, required=["mode"]),
                description=(EXISTING_RESULT if can_present else answer_review.TABLE_SCHEMA["description"]) +
                " If its scope cannot answer the question, use clarification or limitation.")


def schemas(tools, *, has_evidence, can_present=False):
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
    projected = []
    for tool in tools:
        if tool["name"] == "query_source":
            query = tool["input_schema"]
            source_present = {"type": "object", "properties": {}, "additionalProperties": False,
                              "description": "Deliver all returned columns as exploratory PostgreSQL results."}
            tool = dict(tool, input_schema=dict(query, properties={**query["properties"], "present": source_present}))
        elif tool["name"] in QUERIES:
            query = tool["input_schema"]
            tool = dict(tool, input_schema=dict(query, properties={**query.get("properties", {}), "present": presentation}))
        projected.append(tool)
    projected.append(dict(submit, input_schema=dict(spec, properties=combined), description=description))
    return projected


def validation_schema(tool):
    """Query inputs use their real schema. Presentation errors use the answer repair budget."""
    if tool["name"] not in QUERIES:
        return tool
    spec = tool["input_schema"]
    return dict(tool, input_schema=dict(spec, properties={**spec["properties"], "present": {}}))
