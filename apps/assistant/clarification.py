"""Clarification-first turns requested explicitly by the current user."""

import re

from . import answer_review

_REQUEST = re.compile(
    r"(?:^|[.!?]\s+|\bbefore\s+(?:querying|answering),\s+)(?:please\s+)?"
    r"(?:ask\s+me\s+(?:(?:first\s+)?(?!(?:which|what)\s+(?:published\s+)?report\b)(?:which|what|when|whether)\b|(?:a\s+)?clarifying\s+questions?\b)"
    r"|ask\s+(?:me\s+)?(?:for\s+)?clarification\s+first\b)",
    re.I,
)
_QUESTION = re.compile(
    r"(?:which|what|when|where|who|how|should|would|do|does|is|are|"
    r"(?:can|could) you (?:please )?(?:clarify|specify|tell me|confirm))\b[^.!?\n]{1,230}\?",
    re.I,
)
INSTRUCTION = (
    "The user explicitly asked for clarification before any data reads. Ask for the missing details now. "
    'Call submit_answer alone with mode="clarification" and text containing a single concise question. '
    "Use only those fields. Ask about the requested details without asserting results or guessing values."
)


def _request_clause(state):
    start = state["_answer_review"].get("start")
    transcript = state["transcript"]
    if type(start) is not int or not 0 <= start < len(transcript):
        return ""
    entry = transcript[start]
    prompt = entry.get("content")
    if entry.get("role") == "user" and isinstance(prompt, str) and (match := _REQUEST.search(prompt)):
        return re.split(r"[.!?\n]", prompt[match.end():], maxsplit=1)[0].strip() or match[0]
    return ""


def requested(state):
    return bool(_request_clause(state))


def fallback_question(state):
    """Ask about fields named by the user after repeated invalid clarification drafts."""
    clause = _request_clause(state)
    if not clause:
        return None
    fields = [label for pattern, label in (
        (r"\b(?:measure|metric|definition)s?\b", "measure"),
        (r"\b(?:period|date|range|timeframe)s?\b", "reporting period"),
        (r"\b(?:source|dataset)s?\b", "data source"),
        (r"\b(?:timezone|time zone)s?\b", "time zone"),
        (r"\bfilter(?:s|ing)?\b", "filters"),
        (r"\b(?:grain|granularity)\b", "level of detail"),
        (r"\b(?:unit|currency|currencies|units)\b", "units"),
    ) if re.search(pattern, clause, re.I)]
    if len(fields) > 1:
        fields[-2:] = [" and ".join(fields[-2:])]
    labels = ", ".join(fields) or "details"
    return {"mode": "clarification", "text": f"Which {labels} should I use?"}


def schema():
    return {
        "name": answer_review.NAME,
        "description": INSTRUCTION,
        "input_schema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["clarification"]},
                "text": {"type": "string", "description": "One plain question covering the requested details."},
            },
            "required": ["mode", "text"],
            "additionalProperties": False,
        },
    }


def arguments(args):
    """Recover a plain question if the model also supplied an unused questions field."""
    if args.get("mode") != "clarification" or set(args) - {"mode", "text", "questions"}:
        return None
    text = args.get("text")
    if not isinstance(text, str) or text.count("?") != 1:
        return None
    return question_draft([{"text": text}])


def question_draft(blocks):
    """Only direct questions can enter ordinary clarification validation."""
    if len(blocks) != 1:
        return None
    text = blocks[0].get("text", "").strip()
    text = re.sub(r"^(?:to clarify|sure)[,.:—–-]\s*", "", text, flags=re.I)
    if len(text) > 500 or not text.endswith("?"):
        return None
    questions = [part.strip() + "?" for part in text[:-1].split("?")]
    if len(questions) <= 4 and all(_QUESTION.fullmatch(part) for part in questions):
        return {"mode": "clarification", "text": text}
    return None
