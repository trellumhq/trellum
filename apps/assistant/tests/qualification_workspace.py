"""Scripted adapter for the private workspace journey and isolated demo."""
import json

QUESTION = "How much revenue came from each platform?"
CREATE = "Turn that into a report."
EDIT = "Add a chart."
RENAME = "Rename this private report to Monetization Revenue Summary and rebuild it. Keep the existing table and data."
DEMO_QUESTION = "How much revenue came from each platform in the checkout experiment?"


def _result(entry):
    raw = entry["result"]
    return json.loads(raw.split(">\n", 1)[1].rsplit("\n</data>", 1)[0])


def _followup(system):
    marker = '<data source="private-report-follow-up">'
    for block in system:
        if marker in block.get("text", ""):
            return json.loads(block["text"].split(marker, 1)[1].split("</data>", 1)[0])
    return {}


def scripted_provider(config, messages, system, schemas, *, report_slug="player-overview", dataset_id="revenue_daily", **kwargs):
    """Fixed responses. No provider clients or network connections."""
    last = messages[-1]
    prompt = next((m["content"] for m in reversed(messages) if m["role"] == "user" and not m.get("_internal")), "")
    normalized = prompt.split("\n\n[", 1)[0].strip().casefold().rstrip(".?!")
    followup = _followup(system)
    refs = followup.get("last_accepted_result", [])
    draft = followup.get("most_recent_report_draft")
    selected = followup.get("selected_drafts", [])
    if len(selected) == 1:
        draft = selected[0]

    name, args = "submit_answer", {"mode": "help", "text": "This scripted demonstration covers checkout revenue by platform, turning that table into a report, and adding a bar chart to the report."}
    if last.get("is_error"):
        args = {"mode": "limitation", "text": "The requested operation could not be completed."}
    elif normalized in {QUESTION.rstrip("?").casefold(), DEMO_QUESTION.rstrip("?").casefold()} and last["role"] == "user":
        name, args = "query_report_data", {
            "slug": report_slug, "dataset_id": dataset_id, "group_by": ["platform"],
            "metrics": [{"column": "revenue", "agg": "sum"}], "present": {"columns": ["platform", "revenue"]},
        }
    elif last.get("name") == "run_private_source":
        if (last.get("private_result") or {}).get("status") == "preview_preparing":
            args = {"mode": "help", "text": "The private report has built and its preview is being prepared."}
        else:
            args = {"mode": "limitation", "text": "A prepared preview is unavailable."}
    elif last.get("name") in {"save_private_table_report", "append_private_source", "rename_private_report"}:
        saved = _result(last)
        name, args = "run_private_source", {
            "work_id": saved["work_id"], "revision_id": saved["revision_id"], "kind": "report",
        }
    elif normalized == CREATE.rstrip(".").casefold() and len(refs) == 1:
        name, args = "save_private_table_report", {
            "tool_result_id": refs[0]["tool_result_id"], "evidence_hash": refs[0]["evidence_hash"],
        }
    elif last.get("name") == "read_private_revision" and draft:
        files = _result(last)["files"]
        generator = next(f for f in files if f["path"].endswith("generator.py"))
        generator["content"] = "from trellum.components import BarChart\n" + generator["content"]
        generator["content"] = generator["content"].rstrip() + (
            "\n        ctx.add_section('Chart', [BarChart(frame, 'platform', 'revenue', 'Platform revenue', static=True)])\n"
        )
        name, args = "append_private_source", {
            "work_id": draft["work_id"], "expected_revision": draft["revision_id"], "files": files,
        }
    elif normalized == RENAME.rstrip(".").casefold() and draft:
        name, args = "rename_private_report", {
            "work_id": draft["work_id"], "expected_revision": draft["revision_id"], "title": "Monetization Revenue Summary",
        }
    elif normalized in {EDIT.rstrip(".").casefold(), "add a bar chart to that report"} and draft:
        name, args = "read_private_revision", {"work_id": draft["work_id"], "revision_id": draft["revision_id"]}

    yield {
        "type": "response",
        "blocks": [{"type": "tool_use", "name": name, "input": args, "id": f"synthetic-{len(messages)}"}],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    }
