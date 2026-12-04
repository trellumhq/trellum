"""Portal-only tool projections for the opt-in single-query answer path."""
from . import answer_review

QUERIES = {"query_report_data", "query_metric"}
INSTRUCTION = (
    "For a straightforward result from one report or metric, choose the authorized query parameters "
    "to match the user's requested scope. If it fully answers the question, call that query alone "
    "with present.columns (returned column names) and optionally present.chart. Trellum will check "
    "the executed scope and deliver the table. Omit present when exploring, building a draft, or "
    "when further calculation is needed. Clarify material ambiguity before querying. "
    "If presentation needs repair, use submit_answer mode table on the existing result."
)
REPAIR_MODES = ["table", "clarification", "limitation"]


def repair_schema():
    """The one repair can present the existing result or explain what is missing."""
    spec = answer_review.TABLE_SCHEMA["input_schema"]
    fields = dict(spec["properties"], mode={"type": "string", "enum": REPAIR_MODES})
    ordinary = answer_review.SCHEMA["input_schema"]["properties"]
    fields.update({key: ordinary[key] for key in ("text", "questions", "clarify")})
    return dict(answer_review.TABLE_SCHEMA, input_schema=dict(spec, properties=fields, required=["mode"]),
                description=answer_review.TABLE_SCHEMA["description"] +
                " If its scope cannot answer the question, use clarification or limitation.")


def schemas(tools, *, has_evidence):
    """Offer direct presentation only on existing authorized query tools."""
    compact = answer_review.TABLE_SCHEMA["input_schema"]["properties"]
    submit = answer_review.SCHEMA
    spec = submit["input_schema"]
    if has_evidence:
        combined = {**spec["properties"], **compact}
        combined["mode"] = {"type": "string", "enum": [*spec["properties"]["mode"]["enum"], "table"]}
        description = answer_review.TABLE_SCHEMA["description"] + " " + submit["description"]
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
        if tool["name"] in QUERIES:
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
