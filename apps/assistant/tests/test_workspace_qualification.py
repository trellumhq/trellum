"""Offline workspace journey with a scripted provider and real isolated report builds.

Run with TRELLUM_QUALIFICATION_IMAGE set to a local portal image containing the
private renderer. The fixture never initializes a provider client.
"""
import json
import os
import time

import pytest

from apps.assistant import answer_review, context_refs, llm, private_preview, private_runs
from apps.assistant.candidate_access import read_candidate
from apps.assistant.models import AssistantSession
from apps.assistant.tests.private_preview_fixtures import installed_package, trusted_install  # noqa: F401
from apps.assistant.tests.qualification_journey import Envelope
from apps.assistant.tests.qualification_workspace import CREATE, EDIT, QUESTION, RENAME, scripted_provider
from apps.assistant.tests.test_tools import built  # noqa: F401

EXPECTED = [["android", 50], ["ios", 300]]


@pytest.mark.skipif(not os.environ.get("TRELLUM_QUALIFICATION_IMAGE"),
                    reason="A local portal image is required for the isolated build.")
@pytest.mark.heavy
@pytest.mark.django_db(transaction=True)
def test_uncoached_answer_report_and_edit(settings, login, org_admin, studio_tree, assistant_config, built,
                                          trusted_install, monkeypatch, record_property, report_row):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio_tree.org_id)]
    settings.TRELLUM_ANALYSIS_ENABLED = True
    settings.TRELLUM_ANALYSIS_BACKEND = "docker"
    settings.TRELLUM_PRIVATE_ANALYSIS_IMAGE = os.environ["TRELLUM_QUALIFICATION_IMAGE"]
    assistant_config.actions_enabled = True
    assistant_config.save(update_fields=["actions_enabled"])
    session = AssistantSession.objects.create(user=org_admin, studio=studio_tree, org=studio_tree.org, purpose="workspace")
    context = {"actor": org_admin, "studio": studio_tree, "session": session}
    client = login(org_admin)
    client.defaults["HTTP_X_TRELLUM_CHAT_PURPOSE"] = "workspace"
    path = f"/s/{studio_tree.org.slug}/{studio_tree.slug}/api/assistant/sessions/{session.pk}/message"
    envelope = Envelope()
    monkeypatch.setattr(llm, "_adapter", lambda provider: envelope.wrap(scripted_provider))
    observed = {}
    first_revision = None

    def send(body):
        reply = client.post(path, data=json.dumps(body), content_type="application/json")
        assert reply.status_code == 200 and reply.streaming
        for frame in reply.streaming_content:
            if frame.startswith(b"event: "):
                yield json.loads(frame.split(b"\ndata: ", 1)[1])

    try:
        for phase, prompt in (("answer", QUESTION), ("build", CREATE), ("edit", EDIT), ("rename", RENAME)):
            start = time.monotonic()
            calls = envelope.calls
            request_bytes = envelope.request_bytes
            row = observed[phase] = {"outcome": "failed", "first_useful_seconds": None}
            try:
                first_text = None
                events = []
                body = {"message": prompt}
                if phase == "answer":
                    selected = context_refs._report_item(report_row, **context)
                    body["context_refs"] = [{k: selected[k] for k in ("kind", "id", "revision")}]
                for frame in send(body):
                    events.append(frame)
                    if frame["type"] == "text_delta" and first_text is None:
                        first_text = time.monotonic() - start
                if phase == "answer":
                    session.refresh_from_db()
                    review = session.state["_answer_review"]
                    assert review["status"] == "accepted" and review["mode"] == "table"
                    assert envelope.calls - calls == 1
                    read = next(item for item in session.transcript if item.get("name") == "query_report_data")
                    assert review["evidence"] == [{k: v for k, v in answer_review.reference(read).items()
                                                   if k in {"tool_result_id", "evidence_hash"}}]
                    assert sorted(read["provenance"]["rows"]) == EXPECTED
                    delivered = "".join(e["text"] for e in events if e["type"] == "text_delta")
                    assert all(f"| {label} | {value} |" in delivered for label, value in EXPECTED)
                    assert any(e["type"] == "done" for e in events)
                    assert first_text is not None
                    row["first_useful_seconds"] = round(first_text, 3)
                else:
                    pending = next(e for e in events if e["type"] == "private_run_wait")
                    assert private_runs.process_next()
                    assert private_runs.status(pending["id"], **context)["state"] == "succeeded"
                    resumed = list(send({"resume_private_run": pending["id"]}))
                    descriptor = next(e for e in resumed if e["type"] == "private_result")
                    assert any(e["type"] == "done" for e in resumed)
                    assert private_preview.run_once()
                    preview = private_preview.deliver(descriptor["preparation"], **context)
                    _, revision, work, _, data = read_candidate(preview["candidate"], content=True,
                        max_bytes=1024 * 1024, kind="report", **context)
                    assert preview["html"] and preview["revision"] == str(revision.pk)
                    document = json.loads(data)
                    components = [c for section in document["sections"] for c in section["components"]]
                    datasets = {ds["id"]: ds["rows"] for ds in document["datasets"]}
                    assert components[0]["type"] == "DataTable"
                    assert sorted(datasets[components[0]["options"]["df"]]) == EXPECTED
                    if phase == "build":
                        first_revision = revision
                        assert revision.number == 1 and len(components) == 1
                    else:
                        assert revision.number == (2 if phase == "edit" else 3) and revision.parent_id == first_revision.pk
                        assert work.pk == first_revision.work_id
                        chart = next(c["options"] for c in components if c["type"] == "BarChart")
                        assert (chart["x"], chart["y"]) == ("platform", "revenue")
                        assert sorted(datasets[chart["df"]]) == EXPECTED
                        first_revision = revision
                        if phase == "rename":
                            assert document["title"] == "Monetization Revenue Summary"
                            assert "Monetization Revenue Summary" in preview["html"]
                    row["first_useful_seconds"] = round(time.monotonic() - start, 3)
                row["outcome"] = "passed"
            finally:
                row["elapsed_seconds"] = round(time.monotonic() - start, 3)
                row["model_calls"] = envelope.calls - calls
                row["request_bytes"] = envelope.request_bytes - request_bytes
    finally:
        record_property("workspace_qualification", json.dumps({
            "kind": "synthetic_test", "stages": observed, "usage": envelope.observation()["usage"],
        }, sort_keys=True))
