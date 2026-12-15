"""Private source identity, inherited authorization and real PostgreSQL fences."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.assistant import authoring_access as access, authoring_tools as tools, llm, turns, work
from apps.assistant.authoring_models import PrivateInvocation
from apps.assistant.models import AssistantSession, PrivateWork, ProposedAction, WorkRevision, default_state
from apps.assistant.private_preview import overview
from apps.assistant.source_access import policy_fingerprint
from apps.assistant.tools import AssistantToolbox, _MUTATING
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_queries import executor  # noqa: F401
from apps.assistant.tests.test_metric_tools import canonical  # noqa: F401
from apps.assistant.tests.test_message_sse import fake_llm, frames  # noqa: F401
from apps.core.retention import purge_assistant_sessions
from apps.orgs.models import OrgAssistantConfig, OrgMembership
from apps.reports.models import Report
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db(transaction=True)

SOURCE = '''from trellum import BaseReport
from trellum.components import Text

class ExampleReport(BaseReport):
    def generate(self, ctx):
        ctx.add_section("Overview", [Text("A private draft")])
'''
FILES = [{"path": "reports/example/generator.py", "content": SOURCE},
         {"path": "reports/example/report.yaml", "content": "name: Example\nslug: example\n"}]


def make_box(studio, user, session=None):
    session = session or AssistantSession.objects.create(studio=studio, org=studio.org, user=user, purpose='workspace')
    assert turns.claim(session, 300)
    box = AssistantToolbox(studio, actor=user, session=session, role="org_admin", may_write=True)
    box.response_identity, box.call_identity = work.digest(["server-response", uuid.uuid4().hex]), "call-1"
    box.checkpoint = lambda: turns.checkpoint(session)
    access.remember(box)
    return box


@pytest.fixture(autouse=True)
def _private_runtime_active(monkeypatch):
    from apps.assistant import private_runtime
    monkeypatch.setattr(private_runtime, "get_runtime", lambda: object())


@pytest.fixture
def box(studio_tree, org_admin, assistant_config, client):
    client.defaults['HTTP_X_TRELLUM_CHAT_PURPOSE'] = 'workspace'
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    return make_box(studio_tree, org_admin)


def ctx(box):
    return dict(studio=box.studio, actor=box.actor, session=box.session)


def create(box, files=FILES):
    return tools.mutate(box, "create_private_source", {"files": files})


def edit(box, saved, files=FILES):
    box.call_identity = uuid.uuid4().hex
    return tools.mutate(box, "append_private_source", dict(work_id=saved["work_id"],
                        expected_revision=saved["revision_id"], files=files))


def test_ordinary_create_edit_read_exact_parent_and_no_execution(box):
    result = json.loads(box.execute("create_private_source", {"files": FILES}))
    assert result["executed"] is False and result["status"] == "saved_privately"
    saved = json.loads(box.execute("read_private_revision", dict(work_id=result["work_id"], revision_id=result["revision_id"])))
    assert saved["files"] == FILES
    changed = [{**item, "content": item["content"].replace("private draft", "revised draft")} for item in FILES]
    revised = edit(box, result, changed)
    assert revised["number"] == 2
    assert work.read_revision(result["work_id"], revised["revision_id"], **ctx(box))["files"] == changed
    with pytest.raises(work.WorkError, match="latest revision"):
        edit(box, result)
    assert WorkRevision.objects.count() == 2
    assert ProposedAction.objects.count() == 0
    from apps.assistant.models import AgentRun, AnalysisCandidate
    assert not AgentRun.objects.exists() and not AnalysisCandidate.objects.exists()


def test_targeted_report_edit_is_atomic_pinned_and_replayable(box):
    saved = create(box)
    box.call_identity = "change-section"
    args = dict(work_id=saved["work_id"], expected_revision=saved["revision_id"], edits=[
        {"path": FILES[0]["path"], "before": "Overview", "after": "Revenue by channel"},
        {"path": FILES[0]["path"], "before": "A private draft", "after": "Weekly totals"},
    ])
    revised = tools.mutate(box, tools.EDIT_REPORT, args)
    assert revised == tools.mutate(box, tools.EDIT_REPORT, args)
    assert revised["number"] == 2 and revised["work_id"] == saved["work_id"]
    assert work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box))["files"] == FILES
    files = work.read_revision(saved["work_id"], revised["revision_id"], **ctx(box))["files"]
    assert files[0]["content"] == SOURCE.replace("Overview", "Revenue by channel").replace("A private draft", "Weekly totals")
    assert files[1] == FILES[1]
    box.call_identity = "concurrent-edit"
    with pytest.raises(work.WorkError, match="latest revision"):
        tools.mutate(box, tools.EDIT_REPORT, args)
    assert WorkRevision.objects.count() == 2
    assert not ProposedAction.objects.exists()


@pytest.mark.parametrize("before", ["Overview", "verview", "BaseReport", "missing", "", "x" * 8193])
def test_ambiguous_report_edits_do_not_save_partial_work(box, before):
    saved = create(box)
    box.call_identity = "bad-edit"
    with pytest.raises(work.WorkError):
        tools.mutate(box, tools.EDIT_REPORT, dict(work_id=saved["work_id"], expected_revision=saved["revision_id"],
            edits=[{"path": FILES[0]["path"], "before": original, "after": "New title"}
                   for original in ("Overview", before)]))
    assert WorkRevision.objects.count() == 1


@pytest.mark.parametrize("helper", ["result_input.py", "report_input.py"])
def test_generated_input_helpers_are_immutable_to_targeted_edits(box, helper):
    files = FILES + [{"path": "reports/example/" + helper, "content": "# generated"}]
    with pytest.raises(work.WorkError, match="read-only"):
        tools._edit_report({"files": files, "source_hash": work.digest(files)},
                           [{"path": files[-1]["path"], "before": "generated", "after": "changed"}])


@pytest.mark.parametrize("denied", ["actions", "different-work", "extra-snapshots", "read-only"])
def test_targeted_edit_rechecks_action_policy_and_selected_work(box, denied):
    saved = create(box)
    box.call_identity = "change-section"
    args = dict(work_id=saved["work_id"], expected_revision=saved["revision_id"],
                edits=[{"path": FILES[0]["path"], "before": "Overview", "after": "Revenue"}])
    if denied == "actions":
        OrgAssistantConfig.objects.filter(org_id=box.studio.org_id).update(actions_enabled=False)
    elif denied == "different-work":
        box.private_edit_work_id = str(uuid.uuid4())
    elif denied == "extra-snapshots":
        args["source_query_ids"] = []
    else:
        box.may_write = False
    assert box.execute(tools.EDIT_REPORT, args).startswith("Error")
    assert WorkRevision.objects.count() == 1


def test_reply_target_does_not_substitute_the_latest_table():
    from apps.assistant import answer_review
    answer = {"role": "assistant", "content": "Earlier result", "_answer_evidence": [{"tool_result_id": "old"}]}
    entries = [dict(answer, _internal=True), {"role": "assistant", "content": [
        {"type": "text", "text": "Question"}, {"type": "text", "text": "Clarification"}]},
        answer, dict(answer, _answer_evidence=[{"tool_result_id": "new"}])]
    assert answer_review.accepted_answer_index(entries, {"index": 2}) == 2
    assert answer_review.accepted_answer_index(entries) == 3
    assert answer_review.accepted_answer_index(entries, {"index": 0}) is None
    assert answer_review.accepted_answer_index(entries, {"index": 9}) is None
    assert answer_review.accepted_answer_index(entries + [{}] * 200, {"index": 2}) is None


def test_same_invocation_recovers_committed_write_without_ack(box):
    result = create(box)  # simulated lost SSE acknowledgement after transaction commit
    reconstructed = AssistantSession.objects.get(pk=box.session.pk)
    reconstructed._turn_token = box.session._turn_token
    retry = AssistantToolbox(box.studio, actor=box.actor, session=reconstructed, role="org_admin", may_write=True)
    retry.response_identity, retry.call_identity = box.response_identity, box.call_identity
    assert create(retry, list(reversed(FILES))) == result  # canonical file order
    assert PrivateWork.objects.count() == WorkRevision.objects.count() == PrivateInvocation.objects.count() == 1
    row = PrivateInvocation.objects.get()
    assert row.generation == box.session._turn_token and row.expected_revision is None
    with pytest.raises(ValidationError, match="immutable"):
        row.save()


def test_followup_prefers_selected_draft_and_detects_stale_revision(box):
    from apps.assistant import context_refs, source_tools
    first = create(box)
    box.call_identity = "another-draft"
    second = create(box)
    assert "most_recent_report_draft" not in tools.followup_context(box)
    box.session.state["transcript"] = [
        {"role": "user", "content": "Build the report"},
        {"role": "tool", "name": "run_private_source",
         "private_result": {"kind": "report", "work": second["work_id"]}},
    ]
    source_tools.workspace_route(box, "Add a chart", [])
    data = tools.followup_context(box)
    assert data["most_recent_report_draft"] == {
        "work_id": second["work_id"], "revision_id": second["revision_id"], "kind": "report",
    }
    selected = next(row for row in context_refs.choices(kind="work", query="", **ctx(box))["results"]
                    if row["work_id"] == first["work_id"])
    box.context_refs = [{key: selected[key] for key in ("id", "kind", "revision")}]
    source_tools.workspace_route(box, "Add a chart", [selected])
    assert tools.followup_context(box) == {"selected_drafts": [
        {"work_id": first["work_id"], "revision_id": first["revision_id"], "kind": "report"},
    ]}
    stale = copy.deepcopy(box.context_refs)
    latest = edit(box, first)
    assert tools.followup_context(box)["selected_drafts"][0]["revision_id"] == latest["revision_id"]
    box.context_refs = stale
    with pytest.raises(PermissionDenied):
        tools.followup_context(box)


def test_chart_prefixed_message_edits_selected_older_report(box, login, fake_llm):
    from apps.assistant import context_refs
    from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock

    first = create(box)
    box.call_identity = "another-draft"
    second = create(box)
    selected = context_refs.choices(kind="work", query=first["work_id"], **ctx(box))["results"][0]
    ref = {key: selected[key] for key in ("id", "kind", "revision")}
    studio, session = box.studio, box.session
    turns.release(session)
    calls = fake_llm(
        FakeResponse([ToolUseBlock("edit", "append_private_source", {
            "work_id": first["work_id"], "expected_revision": first["revision_id"], "files": FILES,
        })], "tool_use"),
        FakeResponse([ToolUseBlock("finish", "submit_answer", {
            "mode": "help", "text": "The private source revision was saved. It has not been run.",
        })], "tool_use"),
    )
    client = login(box.actor)
    endpoint = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    events = frames(client.post(endpoint, {
        "message": "Store Health ·chart: can you split by country, horizontal and sales stacked by revenue",
        "context_refs": [ref],
    }, content_type="application/json"))
    assert not any(event == "error" for event, _ in events), events
    offered = {tool["name"]: tool["input_schema"] for tool in calls[0]["tools"]}
    assert "create_private_source" not in offered
    assert offered["append_private_source"]["properties"]["work_id"]["enum"] == [first["work_id"]]
    assert PrivateWork.objects.count() == 2
    assert WorkRevision.objects.get(work_id=first["work_id"], number=2).parent_id == uuid.UUID(first["revision_id"])
    assert WorkRevision.objects.filter(work_id=second["work_id"]).count() == 1


def test_open_report_edit_uses_reference_inputs_and_rejects_stale_or_revoked_pins(
    source_context, assistant_config, login, fake_llm,
):
    from apps.assistant import context_refs, source_tools
    from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock
    from apps.assistant.tests.test_private_work import succeeded_query

    studio, actor, session, grant = source_context
    session.authoring_context = {"version": 1, "pins": []}
    session.save(update_fields=["authoring_context"])
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    context = dict(studio=studio, actor=actor, session=session)

    imports = (
        "import json\nfrom pathlib import Path\nimport pandas as pd\n"
        "from trellum import BaseReport\nfrom trellum.components import BarChart, DataSource, FilterBar\n"
        "class ExampleReport(BaseReport):\n    def generate(self, ctx):\n"
    )

    def report(title, column, filter_value, value):
        query = succeeded_query(context, grant, rows=[[value]])
        section = (
            f'        snapshot = json.loads(Path("snapshots/{query.pk}.json").read_text())\n'
            f'        frame = pd.DataFrame(snapshot["rows"], columns=snapshot["columns"]).assign({column}={filter_value!r})\n'
            f'        ctx.add_section({title!r}, [DataSource({column!r}, frame), '
            f'FilterBar({column!r}, frame, [{{"column": {column!r}}}]), '
            f'BarChart(frame, {column!r}, "value", title={title!r}, dataset_id={column!r})])\n'
        )
        manifest = {**FILES[1], "content": f"name: {title}\nslug: example\n"}
        item, revision = work.create_work(
            files=[{**FILES[0], "content": imports + section}, manifest],
            source_query_ids=[query.pk], **context,
        )
        return str(item.pk), revision, query, section

    a, a1, retail, a_section = report("Retail Sales Overview", "channel", "Direct", 42)
    b, b1, regional, b_section = report("Net Sales by Region", "region", "North", 17)
    session.state["_private_edit_work_id"] = b
    session.save(update_fields=["state"])
    refs = {row["work_id"]: {k: row[k] for k in ("kind", "id", "revision")} for row in
            context_refs.choices(kind="work", query="", **context)["results"]}

    merged = [{**FILES[0], "content": imports + a_section + b_section},
              {**FILES[1], "content": "name: Retail Sales Overview\nslug: example\n"}]
    finish = FakeResponse([ToolUseBlock("finish", "submit_answer", {
        "mode": "help", "text": "The requested section was added to Retail Sales Overview.",
    })], "tool_use")
    calls = fake_llm(
        FakeResponse([ToolUseBlock("read-a", "read_private_revision", {
            "work_id": a, "revision_id": str(a1.pk),
        })], "tool_use"),
        FakeResponse([ToolUseBlock("read-b", "read_private_revision", {
            "work_id": b, "revision_id": str(b1.pk),
        })], "tool_use"),
        FakeResponse([ToolUseBlock("edit", "append_private_source", {
            "work_id": a, "expected_revision": str(a1.pk), "files": merged,
            "source_query_ids": [str(retail.pk), str(regional.pk)],
        })], "tool_use"),
        finish,
    )
    endpoint = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}/message"
    client = login(actor)
    payload = {"message": "can you add it to this report instead?", "context_refs": [refs[b]]}

    # Without a visible report the existing conversation result still supplies the fallback.
    fallback = AssistantToolbox(studio, actor=actor, session=session)
    source_tools.workspace_route(fallback, payload["message"], [])
    assert fallback.private_edit_work_id == b

    response = client.post(endpoint, {**payload, "active_report": refs[a]}, content_type="application/json")
    events = frames(response)
    assert not any(event == "error" for event, _ in events), events
    offered = {tool["name"]: tool["input_schema"] for tool in calls[0]["tools"]}
    assert offered["append_private_source"]["properties"]["work_id"]["enum"] == [a]
    assert "create_private_source" not in offered
    assert "read_private_revision" in offered
    assert any(f"work {a}, revision {a1.pk}" in block["text"] for block in calls[0]["system"])
    session.refresh_from_db()
    assert WorkRevision.objects.filter(work_id=a, number=2).exists(), [
        (row.get('name'), row.get('result')) for row in session.state.get('transcript', [])
        if row.get('role') == 'tool'
    ]
    a2 = WorkRevision.objects.get(work_id=a, number=2)
    assert a2.parent_id == a1.pk
    assert a2.content == merged
    assert set(a2.snapshot_query_ids) == {str(retail.pk), str(regional.pk)}
    assert WorkRevision.objects.get(work_id=b).pk == b1.pk
    assert PrivateWork.objects.count() == 2

    session.refresh_from_db()
    assert session.state["_private_edit_work_id"] == a
    assert {"kind": "work", "id": refs[a]["id"], "revision": str(a2.pk)} in session.state["_turn_context_refs"]
    assert session.state["_turn_active_report_ref"] == refs[a]["id"]
    for bad_ref in (refs[a], {**refs[a], "id": a, "revision": str(a2.pk)}):
        rejected = client.post(endpoint, {**payload, "active_report": bad_ref}, content_type="application/json")
        assert rejected.status_code == 403
        assert rejected.json()["code"] == "active_report_changed"
    grant.users.clear()
    fresh_ref = {**refs[a], "revision": str(a2.pk)}
    rejected = client.post(endpoint, {**payload, "active_report": fresh_ref}, content_type="application/json")
    assert rejected.status_code == 403
    assert rejected.json()["code"] == "active_report_changed"
    assert len(calls) == 4 and WorkRevision.objects.count() == 3


def test_private_edit_requires_unambiguous_work_and_allows_explicit_new_report(box):
    from apps.assistant import context_refs, source_tools

    first = create(box)
    box.call_identity = "second-draft"
    second = create(box)
    refs = context_refs.choices(kind="work", query="", **ctx(box))["results"]
    older = next(ref for ref in refs if ref["work_id"] == first["work_id"])
    state = box.session.state
    for attached in ([], refs):
        source_tools.workspace_route(box, "Split by country", attached)
        assert box.private_edit_needs_target
        assert tools.PRIVATE_WRITES.isdisjoint({item["name"] for item in box.schemas})
        assert "draft_selection_needed" in tools.followup_context(box)

    source_tools.workspace_route(box, "Can you make it horizontal?", [older])
    for message in (None, "yes, go ahead", "ok, country horizontal and sales stacked by revenue"):
        source_tools.workspace_route(box, message, [])
        assert box.private_edit_work_id == first["work_id"]
        assert not box.workspace_source_first
    assert "selected private report" in box.execute("append_private_source", {
        "work_id": second["work_id"], "expected_revision": second["revision_id"], "files": FILES,
    })
    assert "selected private report" in box.execute("run_private_source", {
        "work_id": second["work_id"], "revision_id": second["revision_id"], "kind": "report",
    })
    assert "create_private_source" not in {item["name"] for item in box.schemas}
    source_tools.workspace_route(box, "Create a separate new report", [older])
    assert box.private_edit_work_id is None
    box.call_identity = "explicit-new"
    new = json.loads(box.execute("create_private_source", {"files": FILES}))
    assert new["work_id"] not in (first["work_id"], second["work_id"])

    state["transcript"] = [
        {"role": "user", "content": "Build both draft reports"},
        *[{"role": "tool", "name": "run_private_source", "private_result": {"kind": "report", "work": saved["work_id"]}}
          for saved in (first, second)],
    ]
    source_tools.workspace_route(box, "Split the chart by country", [])
    assert box.private_edit_needs_target and box.private_edit_work_id is None


def test_followup_accepted_evidence_requires_usable_same_chat_snapshot(source_context, assistant_config, settings):
    from apps.assistant import answer_review, system_prompt
    from apps.assistant.models import SourceQuery
    from apps.assistant.tests.test_answer_review import evidence
    studio, user, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, user, session)
    query = SourceQuery.objects.create(studio=studio, org=studio.org, user=user, session=session,
        grant=grant, state="succeeded", kind="query", sql="SELECT 1 FROM analytics.sales",
        policy_fingerprint=policy_fingerprint(grant), result={"columns": ["value"], "rows": [[42]],
        "truncated": False, "elapsed_ms": 1, "query": "SELECT 1", "executed_at": timezone.now().isoformat()})
    entry = evidence(query_id=str(query.pk), source_id=grant.pk, policy_revision=query.policy_fingerprint)
    identity = {k: v for k, v in answer_review.reference(entry).items() if k != "context"}
    box.session.state["transcript"] = [entry, {"role": "assistant", "_answer_evidence": [identity],
                                             "content": [{"type": "text", "text": "Result"}]}]
    expected = [{**identity, "kind": "source_query", "source_query_id": str(query.pk)}]
    assert tools.followup_context(box)["last_accepted_result"] == expected
    assert str(query.pk) in system_prompt.build_system_prompt(box)[-1]["text"]
    entry["provenance"]["rows"] = [[43]]
    assert "last_accepted_result" not in tools.followup_context(box)
    entry["provenance"]["rows"] = [[42]]
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        tools.followup_context(box)


@pytest.mark.parametrize("pinned", [False, True])
def test_private_table_tool_resumes_with_original_pilot_setting(box, settings, pinned):
    from apps.assistant import table_reports
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [] if pinned else [str(box.studio.org_id)]
    box.session.state["_answer_review"] = {"grounded_chat": pinned}
    table_reports.pin_turn(box, continuing=True)
    assert (table_reports.NAME in {s["name"] for s in box.schemas}) is pinned
    table_reports.pin_turn(box, continuing=False)
    assert (table_reports.NAME in {s["name"] for s in box.schemas}) is not pinned


def test_private_snapshot_uses_projected_cells_and_rechecks_generation(box, report_row, settings):
    from apps.assistant import answer_review, table_reports
    from apps.assistant.tests.test_answer_review import evidence
    assert table_reports.NAME not in {s["name"] for s in box.schemas}
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(box.studio.org_id)]
    assert table_reports.NAME in {s["name"] for s in box.schemas}
    version = table_reports.report_version(box.studio, report_row.slug)
    entry = evidence("report_query", report=report_row.slug, columns=["platform", "hidden", "value"],
                     rows=[["web", "private raw value", 73]], private_report_version=version)
    entry["input"] = {"slug": report_row.slug, "dataset_id": "sales", "group_by": ["platform"],
                      "metrics": [{"column": "value", "agg": "sum"}]}
    entry["provenance"].update(dataset="sales", group_by=["platform"], rows_after=3, rows_grouped=3, rows_returned=1)
    identity = {k: v for k, v in answer_review.reference(entry).items() if k != "context"}
    box.session.state["transcript"] = [entry, {"role": "assistant", "_answer_evidence": [identity],
                                             "_answer_table_columns": ["value", "platform"]}]
    saved = tools.mutate(box, table_reports.NAME, identity)
    assert tools.mutate(box, table_reports.NAME, identity) == saved
    rev = WorkRevision.objects.get(pk=saved["revision_id"])
    box.session.transcript.append({"role": "assistant", "_answer_evidence": [identity]})
    with pytest.raises(work.WorkError, match="latest accepted table"):
        tools.mutate(box, table_reports.NAME, identity)
    box.session.transcript.pop()
    files = work.read_revision(saved["work_id"], rev.pk, **ctx(box))["files"]
    assert "private raw value" not in str(files)
    path, blob = table_reports.mount(files, rev.provenance, box.session)
    assert path.startswith("snapshots/") and json.loads(blob)["table"] == {"columns": ["value", "platform"], "data": [[73, "web"]]}
    with pytest.raises(work.WorkError, match="cannot be published"):
        table_reports.private_only(rev)
    with pytest.raises(PermissionDenied):
        table_reports.mount(files, [], box.session)
    # A new grouping of the same source updates the input of the existing work.
    entry2 = evidence("report_query", report=report_row.slug, columns=["channel", "value"],
                      rows=[["online", 73]], private_report_version=version)
    entry2["input"] = {**entry["input"], "group_by": ["channel"]}
    entry2["provenance"].update(dataset="sales", group_by=["channel"], rows_after=3, rows_grouped=3, rows_returned=1)
    box.session.state["_answer_review"] = {"start": 2}
    box.session.transcript.append(entry2)
    new_identity = {k: v for k, v in answer_review.reference(entry2).items() if k != "context"}
    box.call_identity = "change-group"
    revised = tools.mutate(box, table_reports.NAME, {**new_identity, "work_id": saved["work_id"],
                                                     "expected_revision": saved["revision_id"]})
    assert revised["work_id"] == saved["work_id"] and revised["number"] == 2
    latest = WorkRevision.objects.get(pk=revised["revision_id"])
    assert json.loads(table_reports.mount(latest.content, latest.provenance, box.session)[1])["table"] == {
        "columns": ["channel", "value"], "data": [["online", 73]]}
    Report.objects.filter(pk=report_row.pk).update(last_built_at=timezone.now())
    with pytest.raises(PermissionDenied):
        work.read_revision(saved["work_id"], rev.pk, **ctx(box))
    box.call_identity = "another-call"
    with pytest.raises(work.WorkError, match="changed"):
        tools.mutate(box, table_reports.NAME, identity)


def test_built_report_dataset_builds_filterable_ratio_from_complete_rows(box, report_row, settings, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from apps.assistant import table_reports
    from apps.assistant.analysis_controller import _revision_request
    from apps.runner.analysis_backend import Identity, Limits
    from trellum.preview.build import build_preview

    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(box.studio.org_id)]
    artifact = box.studio.output_dir / report_row.slug / "data.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    dataset = {"_cols": ["category", "channel", "returned", "orders_n", "extra"],
               "_dict": {"category": ["Footwear", "Tops"], "channel": ["Direct", "Email"]},
               "_data": [[0, 0, 1, 1, "unused"]] * 200 + [[1, 1, 0, 1, "unused"]] * 41}
    artifact.write_text(json.dumps({"_ds_orders": dataset}), encoding="utf-8")
    generator = """import pandas as pd
from trellum import BaseReport
from trellum.components import BarChart, DataSource, FilterBar
from .report_input import load_snapshot

class ExampleReport(BaseReport):
    def generate(self, ctx):
        snapshot = load_snapshot()
        frame = pd.DataFrame(snapshot["rows"], columns=snapshot["columns"])
        ctx.add_section("Returns", [
            DataSource("orders", frame),
            FilterBar("orders", frame, filters=[{"column": "channel"}]),
            BarChart(frame, x="category", y="returned", title="Return Rate by Category", dataset_id="orders",
                     ratios=[{"numerator": "returned", "denominator": "orders_n", "label": "Return Rate"}],
                     y_format="percent"),
        ])
"""
    args = {"files": [{**FILES[0], "content": generator}, FILES[1]],
            "report_dataset": {"slug": report_row.slug, "dataset_id": "orders", "columns": dataset["_cols"][:-1]}}
    saved = json.loads(box.execute("create_private_source", args))
    files = work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box))["files"]
    assert "Footwear" not in str(files)
    loader = next(f for f in files if f["path"].endswith("/report_input.py"))
    with pytest.raises(work.WorkError, match="leave it unchanged"):
        edit(box, saved, [*args["files"], {**loader, "content": loader["content"] + "# changed\n"}])
    with pytest.raises(work.WorkError, match="original report package"):
        edit(box, saved, [{**f, "path": f["path"].replace("/example/", "/other/")} for f in args["files"]])
    assert WorkRevision.objects.count() == 1
    renamed = edit(box, saved, [args["files"][0], {**FILES[1], "content": "name: Returns\nslug: example\n"}])
    rev = WorkRevision.objects.get(pk=renamed["revision_id"])
    assert loader in rev.content
    assert rev.provenance == rev.parent.provenance
    fresh = SimpleNamespace(work_id=rev.work_id, input_revision_id=rev.pk, kind="report")
    profile = SimpleNamespace(limits=Limits(), image="trellum@sha256:" + "a" * 64, profile_id="test")
    config = SimpleNamespace(profile=profile)
    identity = Identity(uuid.uuid4(), uuid.uuid4(), 1)
    _, request, _ = _revision_request(fresh, rev, identity, config, (), ctx(box))
    for item in request.files:
        path = tmp_path / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item.data)
    monkeypatch.setenv("TRELLUM_SNAPSHOTS_DIR", str(tmp_path / "snapshots"))
    document = json.loads(build_preview(tmp_path / "reports" / "example"))
    assert document["title"] == "Returns"
    assert document["datasets"][0]["rows"] == [["Footwear", "Direct", 1, 1]] * 200 + [["Tops", "Email", 0, 1]] * 41
    source, filters, chart = document["sections"][0]["components"]
    assert filters["options"]["dataset_id"] == chart["options"]["dataset_id"] == source["options"]["id"]
    assert chart["options"]["ratios"] == [{"numerator": "returned", "denominator": "orders_n", "label": "Return Rate"}]
    with pytest.raises(work.WorkError, match="cannot be published"):
        table_reports.private_only(rev)
    with pytest.raises(PermissionDenied):
        table_reports.mount_dataset(rev.content, [], **ctx(box))

    artifact.write_text(json.dumps({"_ds_orders": dataset, "_chunk_manifests": {"orders": {}}}), encoding="utf-8")
    with pytest.raises(work.WorkError, match="dataset is chunked"):
        table_reports.mount_dataset(rev.content, rev.provenance, **ctx(box))
    Report.objects.filter(pk=report_row.pk).update(last_built_at=timezone.now())
    with pytest.raises(PermissionDenied):
        _revision_request(fresh, rev, identity, config, (), ctx(box))


def test_full_store_health_snapshot_preserves_report_when_adding_chart(box, settings, tmp_path, monkeypatch):
    from datetime import date
    from pathlib import Path
    from types import SimpleNamespace

    from playwright.sync_api import sync_playwright

    from apps.assistant.analysis_controller import _revision_request
    from apps.runner.analysis_backend import Identity, Limits
    from trellum.preview.build import build_preview
    from trellum.preview.worker import prepare

    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(box.studio.org_id)]
    row = Report.objects.create(studio=box.studio, slug="store-health", name="Store Health", present_in_scan=True)
    artifact = box.studio.output_dir / row.slug / "data.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    today = date(2026, 12, 5)
    columns = ["event_date", "channel", "device", "country", "product", "category", "qty",
               "discount_pct", "gross_revenue", "margin", "returned", "orders_n", "kept_margin", "refunded"]
    rows = []
    for i in range(8678):
        channel = ("Direct", "Email")[i // 2 % 2]
        category = ("Footwear", "Tops", "Outerwear")[i // 4 % 3]
        returned = int(i % (5 if channel == "Direct" else 3) == 0)
        rows.append([(today - timedelta(days=i % 90)).isoformat(), channel, ("Desktop", "Mobile")[i % 2],
                     "NL", f"{category} {i // 12 % 3}", category, 1, (i % 10) / 100, 100, 30,
                     returned, 1, 30 * (1 - returned), 100 * returned])
    events = [
        {"date": "2026-11-12", "end_date": "2026-11-15", "label": "Sale",
         "type": "campaign", "studio": "shared", "default_visible": False},
        {"date": "2026-11-22", "end_date": "", "label": "Stockout",
         "type": "incident", "studio": "shared", "default_visible": True},
    ]
    refund = {"label": "Refund Rate", "format": "percent", "agg": "ratio",
              "numerator": "refunded", "denominator": "gross_revenue"}
    artifact.write_text(json.dumps({"_ds_orders": {"_cols": columns, "_data": rows},
                                   "_events": events, "_metrics": {"refund_rate": refund}}))
    demo = Path(__file__).resolve().parents[3] / "trellum/demo/reports/store-health"
    root = "reports/store-health"
    generator = """import pandas as pd
from trellum.components import BarChart
from . import original
from .report_input import load_snapshot

class StoreHealthEdit(original.StoreHealthReport):
    def generate(self, ctx):
        snapshot = load_snapshot()
        frame = pd.DataFrame(snapshot["rows"], columns=snapshot["columns"])
        frame["event_date"] = pd.to_datetime(frame["event_date"]).dt.date
        ctx.get_connection = lambda name: None
        original.query_df = lambda *args, **kwargs: frame
        super().generate(ctx)
"""
    addition = """        rate = [{"numerator": "returned", "denominator": "orders_n", "label": "Return Rate"}]
        ctx.sections[-1]["components"].append(
            BarChart(frame, x='category', ratios=rate, title='QA Return Rate by Product Category',
                     dataset_id='orders', y_format='percent', horizontal=True)
        )
"""
    saved = tools.mutate(
        box, "create_private_source", {
            "files": [{"path": f"{root}/generator.py", "content": generator},
                      {"path": f"{root}/original.py", "content": (demo / "generator.py").read_text()},
                      *[{"path": f"{root}/{name}", "content": (demo / name).read_text()}
                        for name in ("report.yaml", "queries.py")]],
            "report_dataset": {"slug": row.slug, "dataset_id": "orders", "columns": columns},
        })
    files = work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box))["files"]
    revised = edit(box, saved, [
        {**file, "content": generator + addition} if file["path"] == f"{root}/generator.py" else file
        for file in files if not file["path"].endswith("/report_input.py")
    ])
    rev = WorkRevision.objects.get(pk=revised["revision_id"])
    config = SimpleNamespace(profile=SimpleNamespace(limits=Limits(), image="trellum@sha256:" + "a" * 64,
                                                     profile_id="test"))
    identity = Identity(uuid.uuid4(), uuid.uuid4(), 1)
    monkeypatch.setenv("TRELLUM_SNAPSHOTS_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setenv("FW_NOW", "2026-12-05T12:00:00+00:00")

    def build(revision):
        fresh = SimpleNamespace(work_id=revision.work_id, input_revision_id=revision.pk, kind="report")
        _, request, _ = _revision_request(fresh, revision, identity, config, (), ctx(box))
        for item in request.files:
            path = tmp_path / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item.data)
        return json.loads(build_preview(tmp_path / root))

    original = build(rev.parent)
    updated = build(rev)
    chart = updated["sections"][-1]["components"].pop()
    assert updated == original
    assert revised["work_id"] == saved["work_id"]
    assert chart["type"] == "BarChart"
    assert chart["options"]["horizontal"] and chart["options"]["dataset_id"] == "s1"
    assert chart["options"]["ratios"] == [{"numerator": "returned", "denominator": "orders_n", "label": "Return Rate"}]
    assert original["theme"] == "ocean" and original["events"] == events
    assert original["datasets"][0]["rows"] == rows
    sections = [section["components"] for section in original["sections"]]
    assert [[c["type"] for c in section] for section in sections] == [
        ["DataSource", "FilterBar"], ["Grid"], ["LineChart", "LineChart"], ["KpiRow"],
        ["TreemapChart", "DoughnutChart"], ["ComparisonTable", "ScatterChart"], ["LineChart"],
    ]
    assert [c["type"] for c in sections[1][0]["children"]] == ["KpiCard"] * 4
    assert sections[3][0]["options"]["kpis"][-1] == {"metric": "refund_rate", **refund}
    assert [f["column"] for f in sections[0][1]["options"]["filters"]] == [
        "event_date", "channel", "device", "category", "discount_pct"]
    assert sections[4][1]["options"]["cross_filter"]
    assert sections[5][0]["options"]["conditional_formats"]["Return %"][0]["color"] == "var(--accent-red)"
    assert sections[5][1]["options"]["static"]
    updated["sections"][-1]["components"].append(chart)

    html = prepare(updated)["html"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda request: requests.append(request.url))
        page.route("**/*", lambda route: route.abort())
        page.set_content(html, wait_until="load")
        page.wait_for_function("window._fwPreviewReady === true")
        assert page.locator("html").get_attribute("data-theme") == "ocean"
        assert page.evaluate("Object.values(_chartInstances).map(c => c.config.type).sort()") == [
            "bar", "bubble", "doughnut", "line", "line", "line", "treemap"]
        assert page.locator('[data-anno-type="incident"]').get_attribute("class").endswith("active")
        assert page.locator(".fw-kpi-label").all_text_contents()[-1] == "Refund Rate"
        values = """() => Object.values(_chartInstances)
            .find(c => c.config.type === 'bar').data.datasets[0].data"""
        before = page.evaluate(values)
        assert before
        # The doughnut's native hit callback routes through the matching dropdown.
        page.evaluate("""() => {
            const chart = Object.values(_chartInstances).find(c => c.config.type === 'doughnut');
            chart.options.onClick({}, [{index: chart.data.labels.indexOf('Direct')}]);
        }""")
        page.wait_for_function("""before => JSON.stringify(Object.values(_chartInstances)
            .find(c => c.config.type === 'bar').data.datasets[0].data) !== JSON.stringify(before)""", arg=before)
        assert page.locator('select[data-filter-col="channel"]').input_value() == "Direct"
        assert not errors and not requests
        browser.close()


def test_built_report_dataset_requires_visible_current_report_and_report_turn(box, report_row, settings):
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(box.studio.org_id)]
    args = {"files": FILES, "report_dataset": {"slug": report_row.slug, "dataset_id": "orders", "columns": ["category"]}}
    box.workspace_source_first = True
    schema = next(s for s in box.schemas if s["name"] == "create_private_source")
    assert "report_dataset" not in schema["input_schema"]["properties"]
    with pytest.raises(PermissionDenied, match="report-backed"):
        tools.mutate(box, "create_private_source", args)
    box.workspace_source_first = False
    schema = next(s for s in box.schemas if s["name"] == "create_private_source")
    assert "report_dataset" in schema["input_schema"]["properties"]
    Report.objects.filter(pk=report_row.pk).update(audience=Report.AUDIENCE_PRIVATE)
    settings.TRELLUM_REPORT_SCOPED_ACCESS_READY = False
    with pytest.raises(PermissionDenied):
        tools.mutate(box, "create_private_source", args)
    assert not WorkRevision.objects.exists()


def test_expand_private_report_dataset_keeps_revision_lineage_and_mounts_only_new_projection(
    source_context, assistant_config, report_row, settings,
):
    from apps.assistant import table_reports

    studio, user, session, grant = source_context
    source_report = Report.objects.create(studio=studio, slug="store-health", name="Store Health", present_in_scan=True)
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    box = make_box(studio, user, session)
    access.remember(box, [{"id": f"grant:{grant.pk}", "policy": policy_fingerprint(grant)}])
    path = studio.output_dir / source_report.slug / "data.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"_ds_sales": {
        "_cols": ["store", "sales", "channel", "country", "gross_revenue"],
        "_data": [["Downtown", 2, "Direct", "NL", 120]],
    }}), encoding="utf-8")
    helper = {"path": "reports/example/chart_helpers.py", "content": "UNIT = 'sales'\n"}
    original = {"slug": source_report.slug, "dataset_id": "sales", "columns": ["store", "sales", "channel"]}
    saved = json.loads(box.execute("create_private_source", {"files": FILES + [helper], "report_dataset": original}))
    old = WorkRevision.objects.get(pk=saved["revision_id"])
    old_path, _, _ = table_reports.mount_dataset(old.content, old.provenance, **ctx(box))
    args = {
        "work_id": saved["work_id"], "expected_revision": saved["revision_id"], "files": FILES,
        "report_dataset": {**original, "columns": ["country", *original["columns"], "gross_revenue"]},
    }
    box.call_identity = "expanded-dataset"
    schema = next(item for item in box.schemas if item["name"] == "append_private_source")
    assert "report_dataset" in schema["input_schema"]["properties"]
    for selection, error in [
        ({**args["report_dataset"], "slug": report_row.slug}, "original report and dataset"),
        ({**args["report_dataset"], "dataset_id": "other"}, "original report and dataset"),
        ({**args["report_dataset"], "columns": ["store", "sales", "country"]}, "original dataset columns"),
        ({**args["report_dataset"], "columns": [*original["columns"], "planet"]}, "planet"),
    ]:
        assert error in box.execute("append_private_source", {**args, "report_dataset": selection})
    assert WorkRevision.objects.count() == 1
    result = json.loads(box.execute("append_private_source", args))
    assert json.loads(box.execute("append_private_source", args)) == result
    rev = WorkRevision.objects.get(pk=result["revision_id"])
    assert rev.work_id == old.work_id and rev.parent_id == old.pk
    assert all(pin in rev.provenance for pin in old.provenance)
    assert len(rev.provenance) == len(old.provenance) + 1
    assert helper in rev.content and FILES[1] in rev.content
    assert len([item for item in rev.content if item["path"].endswith("/report_input.py")]) == 1
    new_path, blob, presentation = table_reports.mount_dataset(rev.content, rev.provenance, **ctx(box))
    assert presentation == b"{}"
    assert new_path != old_path and old_path.rsplit("/", 1)[-1] not in str(rev.content)
    assert json.loads(blob) == {
        "columns": [*original["columns"], "country", "gross_revenue"],
        "rows": [["Downtown", 2, "Direct", "NL", 120]],
    }
    box.call_identity = "stale-expansion"
    assert "latest revision" in box.execute("append_private_source", args)
    args["expected_revision"] = str(rev.pk)
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        tools.mutate(box, "append_private_source", args)
    grant.users.add(user)
    Report.objects.filter(pk=source_report.pk).update(last_built_at=timezone.now())
    with pytest.raises(PermissionDenied):
        tools.mutate(box, "append_private_source", args)
    assert PrivateWork.objects.count() == 1 and WorkRevision.objects.count() == 2


@pytest.mark.parametrize("change, message", [
    ("filter", "Preserve"), ("date", "Preserve"), ("measure", "Preserve"),
    ("undeclared", "declared"), ("missing_keys", "complete"), ("truncated", "complete"),
    ("partial", "complete"), ("totals", "reconcile"), ("nullable", "reconcile"),
])
def test_regroup_rejects_changed_scope_or_incomplete_totals(change, message):
    from copy import deepcopy
    from apps.assistant import answer_review, table_reports
    args = {"slug": "store", "dataset_id": "sales", "group_by": ["platform"],
            "metrics": [{"column": "value", "agg": "sum"}]}
    original = {"input": args, "provenance": {**answer_review.query_context("query_report_data", args),
                "columns": ["platform", "value"], "rows": [["web", 22]], "truncated": False,
                "rows_after": 5, "rows_grouped": 5, "rows_returned": 1}}
    updated = deepcopy(original)
    updated["input"]["group_by"] = ["channel"]
    if change == "filter":
        updated["input"]["filters"] = {"region": ["West"]}
    if change == "date":
        updated["input"].update(date_column="day", date_from="2026-01-01")
    if change == "measure":
        updated["input"]["metrics"][0]["agg"] = "mean"
    actual = updated["provenance"]
    actual.update(answer_review.query_context("query_report_data", updated["input"]))
    actual["columns"] = ["channel", "value"]
    if change == "undeclared":
        actual["filters"] = {"region": ["West"]}
    if change == "missing_keys":
        actual["rows_grouped"] = 4
    if change == "truncated":
        actual["truncated"] = True
    if change == "partial":
        original["provenance"]["truncated"] = True
    if change in {"totals", "nullable"}:
        actual["rows"] = [["online", 21 if change == "totals" else None]]
    with pytest.raises(work.WorkError, match=message):
        table_reports._check_regroup(original, updated)


def test_rename_only_changes_manifest_name_and_preserves_edit_target(box):
    saved = create(box, [FILES[0], {**FILES[1], "content": "# user note\nname: Example # title\nslug: example\n"}])
    original = WorkRevision.objects.get(pk=saved["revision_id"])
    box.private_edit_work_id = saved["work_id"]
    assert "create_private_source" not in {schema["name"] for schema in box.schemas}
    with pytest.raises(work.WorkError, match="Use the selected private report's work ID and revision"):
        create(box)
    box.call_identity = "rename"
    args = {"work_id": saved["work_id"], "expected_revision": saved["revision_id"], "title": 'Revenue: "Net"'}
    renamed = tools.mutate(box, "rename_private_report", args)
    assert tools.mutate(box, "rename_private_report", args) == renamed
    r = WorkRevision.objects.get(pk=renamed["revision_id"])
    assert r.parent_id == original.pk and r.work_id == original.work_id
    by_path = {f["path"]: f["content"] for f in r.content}
    assert by_path[FILES[0]["path"]] == SOURCE
    assert by_path[FILES[1]["path"]] == f'# user note\nname: {json.dumps(args["title"])} # title\nslug: example\n'
    box.call_identity = "stale-rename"
    with pytest.raises(work.WorkError):
        tools.mutate(box, "rename_private_report", {**args, "title": "Another title"})
    assert PrivateWork.objects.count() == 1 and WorkRevision.objects.count() == 2


def test_copy_private_report_and_repair_existing_copy(source_context, assistant_config, report_row, settings):
    from apps.assistant import context_refs, grounded_chat, query_recipes, source_tools, system_prompt, table_reports
    from apps.assistant.tests.test_private_work import succeeded_query

    studio, actor, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, actor, session)
    query = succeeded_query(ctx(box), grant, rows=[[42]])
    dataset = {"slug": report_row.slug, "dataset_id": "sales", "columns": ["channel", "returns"]}
    path = studio.output_dir / report_row.slug / "data.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"_ds_sales": {
        "_cols": ["channel", "returns"], "_data": [["Direct", 2], ["Partner", 4]],
    }}), encoding="utf-8")
    generator = {**FILES[0], "content": SOURCE + "# Return Rate by Product Category and Returned Orders by Channel\n"}
    manifest = {**FILES[1], "content": "# filter defaults\nname: Original # keep comment\nslug: example\n"}
    saved = json.loads(box.execute("create_private_source", {
        "files": [generator, manifest], "source_query_ids": [str(query.pk)], "report_dataset": dataset,
    }))
    original = WorkRevision.objects.get(pk=saved["revision_id"])
    original_recipes = query_recipes.read(saved["work_id"], saved["revision_id"], **ctx(box))
    original_dataset = table_reports.mount_dataset(original.content, original.provenance, **ctx(box))

    box.call_identity = "incorrect-copy"
    incorrect = create(box, [{**f, "path": f["path"].replace("/example/", "/old/")} for f in FILES])
    refs = {ref["work_id"]: ref for ref in context_refs.choices(kind="work", query="", **ctx(box))["results"]}
    args = {"source_work_id": saved["work_id"], "expected_source_revision": saved["revision_id"],
            "title": "Workspace QA Separate Snapshot"}
    source_tools.workspace_route(box, "Explicitly create a separate private report snapshot titled "
                                "'Workspace QA Separate Snapshot' of this report.", [refs[saved["work_id"]]],
                                active_report=refs[saved["work_id"]])
    assert box.private_edit_work_id is None and not box.workspace_source_first
    schemas = grounded_chat.schemas(box.schemas, has_evidence=False, explicit_report=True)
    offered = next(schema["input_schema"] for schema in schemas if schema["name"] == tools.COPY_REPORT)
    assert set(offered["required"]) == set(args)
    assert set(offered["properties"]) == set(args) | {"destination_work_id", "expected_destination_revision"}
    assert tools.COPY_REPORT in system_prompt.build_system_prompt(box)[0]["text"]

    box.call_identity = "exact-copy"
    copy_pins = access.merge(original.provenance, access.inherited(box))
    copied = json.loads(box.execute(tools.COPY_REPORT, args))
    assert copied == json.loads(box.execute(tools.COPY_REPORT, args))
    assert copied["work_id"] not in (saved["work_id"], incorrect["work_id"])
    assert "different arguments" in box.execute(tools.COPY_REPORT, {**args, "title": "Another title"})

    destination = refs[incorrect["work_id"]]
    box.context_refs = [{key: destination[key] for key in ("kind", "id", "revision")}]
    box.session.state["_turn_context_refs"] = [box.context_refs[0].copy()]
    source_tools.workspace_route(box, "Repair this existing copy using the original private report.", [destination])
    assert box.private_edit_work_id == incorrect["work_id"]
    schema = next(schema["input_schema"] for schema in box.schemas if schema["name"] == tools.COPY_REPORT)
    assert schema["properties"]["destination_work_id"]["enum"] == [incorrect["work_id"]]
    assert set(schema["required"]) == set(offered["properties"])
    assert "create_private_source" not in {schema["name"] for schema in box.schemas}

    box.call_identity = "repair-copy"
    existing = {"destination_work_id": incorrect["work_id"], "expected_destination_revision": incorrect["revision_id"]}
    assert "selected private report" in box.execute(tools.COPY_REPORT, args)
    assert "both the destination" in box.execute(tools.COPY_REPORT, {**args, "destination_work_id": incorrect["work_id"]})
    assert "selected private report" in box.execute(tools.COPY_REPORT, {**args,
        "destination_work_id": copied["work_id"], "expected_destination_revision": copied["revision_id"]})
    repair_pins = access.merge(original.provenance, access.inherited(box),
                              WorkRevision.objects.get(pk=incorrect["revision_id"]).provenance)
    repaired = json.loads(box.execute(tools.COPY_REPORT, {**args, **existing}))
    assert repaired == json.loads(box.execute(tools.COPY_REPORT, {**args, **existing}))
    assert repaired["work_id"] == incorrect["work_id"]
    assert box.context_refs[0]["revision"] == box.session.state["_turn_context_refs"][0]["revision"] == repaired["revision_id"]

    for result, parent, pins in ((copied, None, copy_pins),
                                 (repaired, uuid.UUID(incorrect["revision_id"]), repair_pins)):
        row = WorkRevision.objects.get(pk=result["revision_id"])
        assert row.parent_id == parent
        assert row.provenance == pins
        assert all(pin in row.provenance for pin in original.provenance)
        assert row.snapshot_query_ids == original.snapshot_query_ids == [str(query.pk)]
        assert len(row.content) == 3
        assert row.content == [
            {**f, "content": f['content'].replace("name: Original", 'name: "Workspace QA Separate Snapshot"')}
            if f["path"] == manifest["path"] else f for f in original.content
        ]
        assert table_reports.mount_dataset(row.content, row.provenance, **ctx(box)) == original_dataset
        assert query_recipes.read(result["work_id"], result["revision_id"], **ctx(box)) == original_recipes
    assert WorkRevision.objects.filter(work=original.work).get().content == original.content

    box.call_identity = "stale-destination"
    assert "latest revision" in box.execute(tools.COPY_REPORT, {**args, **existing})
    grant.users.clear()
    box.call_identity = "repair-copy"
    assert box.execute(tools.COPY_REPORT, {**args, **existing}).startswith("Error:")
    assert PrivateWork.objects.count() == 3 and WorkRevision.objects.count() == 4


def test_copy_private_report_fences_source_revision_and_replays_committed_copy(box):
    saved = create(box)
    args = {"source_work_id": saved["work_id"], "expected_source_revision": saved["revision_id"], "title": "Copy"}
    destination = {"destination_work_id": saved["work_id"], "expected_destination_revision": saved["revision_id"]}
    box.call_identity = "copy"
    assert "different from the source" in box.execute(tools.COPY_REPORT, {**args, **destination})
    copied = json.loads(box.execute(tools.COPY_REPORT, args))
    latest = edit(box, saved)
    box.call_identity = "stale-source"
    assert "source report changed" in box.execute(tools.COPY_REPORT, args)
    box.call_identity = "copy"
    assert json.loads(box.execute(tools.COPY_REPORT, args)) == copied
    assert "different arguments" in box.execute(tools.COPY_REPORT, {**args, "expected_source_revision": latest["revision_id"]})
    assert PrivateWork.objects.count() == 2 and WorkRevision.objects.count() == 3


def test_copy_private_report_repairs_from_kept_revision_after_invalid_edit(box):
    saved = create(box)
    source_work = work.keep_revision(saved["work_id"], saved["revision_id"], **ctx(box))
    invalid_files = [FILES[0], {**FILES[1], "content": "name: [\n"}]
    latest = edit(box, saved, invalid_files)
    box.call_identity = "create-destination"
    destination = create(box)

    box.call_identity = "repair-from-kept"
    repaired = json.loads(box.execute(tools.COPY_REPORT, {
        "source_work_id": saved["work_id"],
        "expected_source_revision": saved["revision_id"],
        "destination_work_id": destination["work_id"],
        "expected_destination_revision": destination["revision_id"],
        "title": "Repaired",
    }))
    row = WorkRevision.objects.get(pk=repaired["revision_id"])
    assert str(row.work_id) == destination["work_id"]
    assert str(row.parent_id) == destination["revision_id"]
    assert row.content == [FILES[0], {**FILES[1], "content": 'name: "Repaired"\nslug: example\n'}]
    source_work.refresh_from_db()
    assert str(source_work.kept_revision_id) == saved["revision_id"]
    original = WorkRevision.objects.get(pk=saved["revision_id"])
    assert original.content == FILES
    assert WorkRevision.objects.filter(work=source_work).count() == 2
    assert WorkRevision.objects.get(pk=latest["revision_id"]).content == invalid_files


@pytest.mark.parametrize("foreign", ["actor", "studio", "session"])
def test_copy_private_report_refuses_foreign_source_and_destination(box, foreign, make_user, other_studio):
    saved = create(box)
    studio = other_studio if foreign == "studio" else box.studio
    actor = make_user("other-author@example.test") if foreign == "actor" else box.actor
    session = AssistantSession.objects.create(studio=studio, org=studio.org, user=actor, purpose="workspace")
    outside = PrivateWork.objects.create(studio=studio, org=studio.org, user=actor, session=session)
    args = {"source_work_id": saved["work_id"], "expected_source_revision": saved["revision_id"], "title": "Copy"}
    box.call_identity = "foreign-copy"
    assert work.DENIED in box.execute(tools.COPY_REPORT, {**args, "source_work_id": str(outside.pk)})
    assert work.DENIED in box.execute(tools.COPY_REPORT, {**args,
        "destination_work_id": str(outside.pk), "expected_destination_revision": saved["revision_id"]})
    assert WorkRevision.objects.count() == PrivateInvocation.objects.count() == 1


@pytest.mark.parametrize("files", [
    FILES[:1],
    [*FILES, {"path": "reports/other/helpers.py", "content": "VALUE = 1\n"}],
    [FILES[0], {**FILES[1], "content": "name: Example\nkind: analysis\n"}],
])
def test_copy_private_report_rejects_non_report_packages(box, files):
    saved = create(box, files)
    box.call_identity = "invalid-package-copy"
    assert box.execute(tools.COPY_REPORT, {"source_work_id": saved["work_id"],
        "expected_source_revision": saved["revision_id"], "title": "Copy"}).startswith("Error:")
    assert WorkRevision.objects.count() == PrivateInvocation.objects.count() == 1


def test_copy_private_report_recovers_repair_receipt_and_destination_pin(box):
    from apps.assistant import context_refs, storage

    source, original = work.create_work(files=FILES, **ctx(box))
    destination, previous = work.create_work(files=FILES, **ctx(box))
    row = box.session
    attached = next(ref for ref in context_refs.choices(kind="work", query="", **ctx(box))["results"]
                    if ref["work_id"] == str(destination.pk))
    row.state["_turn_context_refs"] = [attached]
    box.call_identity = "repair-receipt"
    args = {"source_work_id": str(source.pk), "expected_source_revision": str(original.pk),
            "destination_work_id": str(destination.pk), "expected_destination_revision": str(previous.pk),
            "title": "Repaired"}
    row.transcript.append({"role": "assistant", "_response_identity": box.response_identity,
        "_generation": str(row._turn_token), "content": [
            {"type": "tool_use", "id": box.call_identity, "name": tools.COPY_REPORT, "input": args},
        ]})
    turns.checkpoint(row)
    result = json.loads(box.execute(tools.COPY_REPORT, args))
    turns.release(row)
    assert storage.reconcile(row)
    assert json.loads(row.transcript[-1]["result"]) == result
    assert row.state["_turn_context_refs"][0]["revision"] == result["revision_id"]
    assert WorkRevision.objects.count() == 3


def test_copy_private_report_preserves_expired_query_recipe(source_context, assistant_config):
    from apps.assistant import query_recipes
    from apps.assistant.tests.test_private_work import expire_query_result, succeeded_query

    studio, actor, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, actor, session)
    query = succeeded_query(ctx(box), grant, rows=[[1]])
    source, revision = work.create_work(files=FILES, source_query_ids=[query.pk], **ctx(box))
    original = query_recipes.read(source.pk, revision.pk, **ctx(box))
    expire_query_result(query)
    saved = json.loads(box.execute(tools.COPY_REPORT, {"source_work_id": str(source.pk),
        "expected_source_revision": str(revision.pk), "title": "Copy"}))
    assert query_recipes.read(saved["work_id"], saved["revision_id"], **ctx(box)) == original
    assert original["snapshot_query_ids"] == [str(query.pk)]


def test_identity_argument_conflict_does_not_write(box):
    create(box)
    changed = [{**FILES[0], "content": SOURCE + "# changed\n"}, FILES[1]]
    with pytest.raises(work.WorkError, match="different arguments"):
        create(box, changed)
    assert WorkRevision.objects.count() == 1


def test_call_ids_can_repeat_in_different_responses(box):
    first = create(box)
    box.response_identity = work.digest("another-provider-response")
    second = create(box)
    assert first["work_id"] != second["work_id"]
    assert PrivateInvocation.objects.count() == 2


def test_identity_insert_failure_rolls_source_back(box, monkeypatch):
    def failed(*args, **kwargs):
        raise RuntimeError("simulated database interruption")
    monkeypatch.setattr(PrivateInvocation.objects, "create", failed)
    with pytest.raises(RuntimeError):
        create(box)
    assert not WorkRevision.objects.exists() and not PrivateWork.objects.exists()


@pytest.mark.parametrize("change", ["actor_none", "other_user", "other_chat", "report_scope", "selected_report", "inactive", "policy", "role", "no_lease"])
def test_fresh_full_private_write_authority(box, viewer, report_row, change):
    if change == "actor_none":
        box.actor = None
    elif change == "other_user":
        box.actor = viewer
    elif change == "other_chat":
        other = AssistantSession.objects.create(studio=box.studio, org=box.studio.org, user=viewer)
        other._turn_token = box.session._turn_token
        box.session = other
    elif change == "report_scope":
        AssistantSession.objects.filter(pk=box.session.pk).update(scope="report")
    elif change == "selected_report":
        box.report_id = report_row.pk
    elif change == "inactive":
        type(box.actor).objects.filter(pk=box.actor.pk).update(is_active=False)
    elif change == "policy":
        OrgAssistantConfig.objects.filter(org=box.studio.org).update(actions_enabled=False)
    elif change == "role":
        OrgMembership.objects.filter(user=box.actor).update(role="member")
        StudioMembership.objects.update_or_create(user=box.actor, studio=box.studio, defaults={"role": "viewer"})
    else:
        AssistantSession.objects.filter(pk=box.session.pk).update(in_flight_until=None)
    result = box.execute("create_private_source", {"files": FILES})
    assert result.startswith("Error"), result
    assert not WorkRevision.objects.exists()


def test_private_classification_and_actor_none_read_compatibility(box):
    assert tools.PRIVATE_WRITES <= _MUTATING
    schemas = {s["name"]: s for s in tools.AUTHORING_SCHEMAS}
    assert schemas["create_private_source"]["mutation_scope"] == "private"
    assert "create_private_source" in {s["name"] for s in box.schemas}
    no_actor = AssistantToolbox(box.studio)
    assert tools.AUTHORING_NAMES.isdisjoint(s["name"] for s in no_actor.schemas)
    assert not no_actor.execute("list_reports", {}).startswith("Error")


def test_fixed_guidance_and_source_format(box, monkeypatch):
    from trellum.agent import agentdoc
    monkeypatch.chdir("/tmp")
    result = json.loads(box.execute("private_source_guidance", {"topic": "generator"}))
    assert result["guidance"] == agentdoc.guide("generator").render()[:24000]
    starter = json.loads(box.execute("private_source_guidance", {"topic": "report-starter"}))
    assert "# analyst" in starter["guidance"] and "# design" in starter["guidance"]
    assert "# generator" in starter["guidance"] and "# snapshots" in starter["guidance"]
    assert "ratios of filtered sums" in starter["guidance"] and "slider needs a varying numeric column" in starter["guidance"]
    assert len(starter["guidance"]) < 32000
    for skill_topic in ("analyst", "design"):
        skill_res = json.loads(box.execute("private_source_guidance", {"topic": skill_topic}))
        assert skill_res["guidance"] == agentdoc.guide(skill_topic).render()[:24000]
    for args in ({"topic": "../../etc/passwd"}, {"topic": "generator", "path": "/etc/passwd"}):
        assert box.execute("private_source_guidance", args).startswith("Error")
    assert box.execute("create_private_source", {"files": FILES + [{"path": "pyproject.toml", "content": ""}]}).startswith("Error")
    assert box.execute("create_private_source", {"files": FILES, "source_policies": []}).startswith("Error")


def test_legacy_context_fails_private_only(box):
    AssistantSession.objects.filter(pk=box.session.pk).update(authoring_context=None,
        state={"transcript": [{"role": "assistant", "content": [{"type": "text", "text": "old copied data"}]}]})
    access.remember(box)
    with pytest.raises(PermissionDenied, match="earlier context"):
        create(box)
    assert not box.execute("list_reports", {}).startswith("Error")


def test_report_dependencies_survive_copy_edit_keep_and_retention(box, report_row, settings):
    access.reports_disclosed(box, [report_row.slug], source=True)
    first = create(box)
    revised = edit(box, first)
    rows = list(WorkRevision.objects.order_by("number"))
    assert rows[0].provenance == rows[1].provenance == [access.report_pin(report_row, source=True)]
    work.keep_revision(first["work_id"], revised["revision_id"], **ctx(box))
    turns.release(box.session)  # finished owner; active/uncertain owners defer age cleanup
    settings.RETENTION = {**settings.RETENTION, "assistant_session_days": 1}
    AssistantSession.objects.filter(pk=box.session.pk).update(updated_at=timezone.now() - timedelta(days=2))
    # An already-empty transcript shell is not a new clear on every pass.
    assert purge_assistant_sessions()[1] == 0
    box.session.refresh_from_db()
    assert box.session.transcript == [] and box.session.authoring_context["pins"]
    OrgAssistantConfig.objects.filter(org=box.studio.org).update(share_report_source=False)
    for call in (lambda: work.read_revision(first["work_id"], revised["revision_id"], **ctx(box)),
                 lambda: work.keep_revision(first["work_id"], revised["revision_id"], **ctx(box)),
                 lambda: work.list_work(**ctx(box)), lambda: overview(**ctx(box))):
        with pytest.raises(PermissionDenied):
            call()


def test_report_deleted_slug_cannot_be_rebound(box, report_row):
    access.reports_disclosed(box, [report_row.slug])
    saved = create(box)
    slug = report_row.slug
    report_row.delete()
    Report.objects.create(studio=box.studio, slug=slug, name="Replacement")
    with pytest.raises(PermissionDenied):
        work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box))
    assert box.execute("list_private_work", {}).startswith("Error")


def test_source_policy_dependencies_independent_of_queries_and_transcript(source_context, assistant_config):
    studio, user, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, user, session)
    from apps.assistant import source_tools
    assert not source_tools.execute(box, "list_data_sources", {}).startswith("Error")
    first = create(box)
    second = edit(box, first)
    row = WorkRevision.objects.get(pk=second["revision_id"])
    assert row.provenance == [{"id": "grant:" + str(grant.pk), "policy": policy_fingerprint(grant)}]
    AssistantSession.objects.filter(pk=session.pk).update(state=default_state())
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        work.read_revision(first["work_id"], second["revision_id"], **ctx(box))
    with pytest.raises(PermissionDenied):
        create(box)


def test_reading_work_inherits_prior_lineage_into_new_work(box, report_row):
    source, revision = work.create_work(**ctx(box), files=FILES, dependencies=[access.report_pin(report_row)])
    assert not box.execute("read_private_revision", {"work_id": str(source.pk), "revision_id": str(revision.pk)}).startswith("Error")
    saved = create(box)
    assert WorkRevision.objects.get(pk=saved["revision_id"]).provenance == revision.provenance
    Report.objects.filter(pk=report_row.pk).update(present_in_scan=False)
    with pytest.raises(PermissionDenied):
        work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box))


def test_quota_rejection_commits_neither_source_nor_identity(box, settings):
    settings.TRELLUM_WORK_CHAT_BYTES = 1
    with pytest.raises(work.WorkLimitReached):
        create(box)
    assert not PrivateInvocation.objects.exists() and not PrivateWork.objects.exists()


def test_dependency_bounds(box):
    access.remember(box, [{"id": "report:" + str(n), "policy": "a" * 64} for n in range(access.MAX_PINS + 1)])
    with pytest.raises(PermissionDenied, match="limit"):
        create(box)
    assert len(box.session.authoring_context["pins"]) <= access.MAX_PINS


@pytest.mark.heavy
def test_metadata_page_is_sql_25_without_blob_decryption_or_n_plus_one(box, report_row):
    pins = [access.report_pin(report_row)]
    for _ in range(26):
        source, revision = work.create_work(**ctx(box), files=FILES, dependencies=pins)
    with CaptureQueriesContext(connection) as captured:
        page = work.list_work(**ctx(box))
        assert len(page.object_list) == 25 and page.has_next()
    assert len(captured) <= 14
    assert all('"content"' not in q["sql"].lower() and '"state"' not in q["sql"].lower() for q in captured)
    assert not any("pins" in key for row in page for key in row)


@pytest.mark.heavy
def test_stale_turn_cannot_save_release_or_replay(box):
    first = create(box)
    old_token = box.session._turn_token
    AssistantSession.objects.filter(pk=box.session.pk).update(in_flight_until=timezone.now() - timedelta(seconds=1))
    replacement = AssistantSession.objects.get(pk=box.session.pk)
    assert turns.claim(replacement, 300)
    replacement.state["transcript"] = [{"role": "user", "content": "new generation"}]
    turns.checkpoint(replacement)
    box.session.state["transcript"] = [{"role": "user", "content": "stale overwrite"}]
    with pytest.raises(PermissionDenied, match="expired"):
        turns.checkpoint(box.session, release=True)
    with pytest.raises(PermissionDenied):
        create(box)
    turns.release(box.session)
    current = AssistantSession.objects.get(pk=box.session.pk)
    assert current.turn_token == replacement._turn_token != old_token
    assert current.state == replacement.state
    assert WorkRevision.objects.count() == 1


@pytest.mark.heavy
def test_duplicate_invocations_serialize_in_postgresql(box):
    barrier = threading.Barrier(2)
    def invoke():
        try:
            barrier.wait(timeout=10)
            return create(box)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [future.result(timeout=20) for future in [pool.submit(invoke), pool.submit(invoke)]]
    assert first == second
    assert WorkRevision.objects.count() == PrivateInvocation.objects.count() == 1


@pytest.mark.heavy
def test_provider_tool_boundary_fences_replaced_turn(box, monkeypatch):
    def adapter(*args, **kwargs):
        AssistantSession.objects.filter(pk=box.session.pk).update(turn_token=uuid.uuid4())
        yield {"type": "response", "blocks": [{"type": "tool_use", "id": "same", "name": "create_private_source", "input": {"files": FILES}}],
               "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}}
    monkeypatch.setattr(llm, "_adapter", lambda provider: adapter)
    with pytest.raises(PermissionDenied):
        list(llm.stream_turn(llm.LLMConfig(provider="anthropic", api_key="synthetic"), box.session.state,
                             "Create a report", toolbox=box, system_blocks=[]))
    assert not PrivateInvocation.objects.exists()


def test_report_document_alias_is_pinned_before_copied_text(box, report_row):
    directory = box.studio.project_root / "reports" / "source-directory"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.yaml").write_text("slug: " + report_row.slug + "\nname: Alias\n")
    (directory / "queries.py").write_text("# copied private metric definition\n")
    assert "copied private" in box.execute("read_doc", {"path": "reports/source-directory/queries.py"})
    saved = create(box)
    assert access.report_pin(report_row, source=True) in WorkRevision.objects.get(pk=saved["revision_id"]).provenance


def test_catalog_context_binds_stable_report_identity(box, report_row):
    # Use the actual project catalog disclosure site, including cached inventories.
    reports = box.reports()
    assert reports and access.report_pin(report_row) in access.inherited(box)
    create(box)
    # Even a matching slug and manually reused primary key cannot revive an old identity.
    Report.objects.filter(pk=report_row.pk).update(first_seen_at=timezone.now() + timedelta(seconds=1))
    with pytest.raises(PermissionDenied):
        work.list_work(**ctx(box))


def test_candidate_and_preview_lineage_do_not_drop_report_dependencies(box, report_row):
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    from apps.assistant import analysis_candidates, private_preview
    access.reports_disclosed(box, [report_row.slug])
    saved = create(box)
    revision = WorkRevision.objects.get(pk=saved["revision_id"])
    source, revision, candidate = synthetic_candidate(ctx(box), revision=revision)
    assert candidate.provenance == revision.provenance
    assert private_preview._candidate(candidate.pk, **ctx(box))[0].pk == candidate.pk
    assert analysis_candidates.list_candidates(source.pk, **ctx(box)).object_list[0]["id"] == candidate.pk
    Report.objects.filter(pk=report_row.pk).update(present_in_scan=False)
    for call in (lambda: private_preview._candidate(candidate.pk, **ctx(box)),
                 lambda: analysis_candidates.list_candidates(source.pk, **ctx(box)),
                 lambda: private_preview.overview(**ctx(box))):
        with pytest.raises(PermissionDenied):
            call()


def test_real_metric_tool_result_adds_durable_report_dependency(box, report_row, canonical):
    from apps.assistant.tests.test_metric_tools import args
    result = json.loads(box.execute("query_metric", args()))
    assert result["status"] == "answered"
    saved = create(box)
    assert access.report_pin(report_row) in WorkRevision.objects.get(pk=saved["revision_id"]).provenance


@pytest.mark.heavy
def test_source_pause_completes_batch_and_resume_preserves_private_identity(source_context, assistant_config, login, monkeypatch, executor):
    from apps.assistant import source_continuations, source_queries
    studio, user, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    calls = []
    def adapter(*args, **kwargs):
        calls.append(copy.deepcopy(args[1]))
        blocks = ([{"type": "tool_use", "id": "save", "name": "create_private_source", "input": {"files": FILES}},
                   {"type": "tool_use", "id": "query", "name": "query_source", "input": {"source_id": grant.pk, "sql": "SELECT count(*) FROM analytics.sales"}},
                   {"type": "tool_use", "id": "deferred", "name": "create_private_source", "input": {"files": FILES}}] if len(calls) == 1 else
                  [{"type": "tool_use", "id": "finish", "name": "submit_answer", "input": {"mode": "help", "text": "The private source revision was saved. It has not been run."}}])
        yield {"type": "response", "response_id": "provider-response", "blocks": blocks, "stop_reason": "tool_use",
               "usage": {"input_tokens": 1, "output_tokens": 1}}
    monkeypatch.setattr(llm, "_adapter", lambda provider: adapter)
    base = f"/s/{studio.org.slug}/{studio.slug}/api/assistant/sessions/{session.pk}"
    client = login(user)
    events = frames(client.post(base + "/message", data=json.dumps({"message": "Create a private report, then inspect sales"}), content_type="application/json"))
    pending = next(data for name, data in events if name == "source_wait")
    session.refresh_from_db()
    assert not session.state.get("_continuation_error")
    assistant = next(e for e in session.transcript if e["role"] == "assistant")
    results = [e for e in session.transcript if e["role"] == "tool"]
    assert {e["tool_use_id"] for e in results} == {b["id"] for b in assistant["content"]}
    invocation = PrivateInvocation.objects.get(session=session)
    assert invocation.response_identity == assistant["_response_identity"] and invocation.call_identity == "save"
    assert "Not executed" in results[-1]["result"] and WorkRevision.objects.count() == 1
    assert pending["server_owned"]
    assert source_queries.process_next(worker_id="private-identity-test")
    assert source_continuations.process_next()
    assert not source_continuations.process_next()
    session.refresh_from_db()
    assert session.visible_transcript[-1]["content"][0]["text"] == "The private source revision was saved. It has not been run."
    assert executor.execute_query.call_count == 1
    assert len(calls) == 2 and WorkRevision.objects.count() == 1
    assert PrivateInvocation.objects.get().pk == invocation.pk


@pytest.mark.heavy
def test_old_stream_finally_cannot_overwrite_new_view_turn(box, login, monkeypatch):
    def stream(config, state, message, **kwargs):
        yield {"type": "text_delta", "text": "stale buffered content"}
        AssistantSession.objects.filter(pk=box.session.pk).update(in_flight_until=timezone.now() - timedelta(seconds=1))
        replacement = AssistantSession.objects.get(pk=box.session.pk)
        assert turns.claim(replacement, 300)
        replacement.state["transcript"] = [{"role": "user", "content": "replacement turn"}]
        turns.checkpoint(replacement)
        state["transcript"] = [{"role": "assistant", "content": [{"type": "text", "text": "stale final save"}]}]
        yield {"type": "done"}
    turns.release(box.session)
    monkeypatch.setattr(llm, "stream_turn", stream)
    base = f"/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}"
    events = frames(login(box.actor).post(base + "/message", data=json.dumps({"message": "Explain"}), content_type="application/json"))
    assert not any(name in ("text_delta", "done") for name, _ in events)
    current = AssistantSession.objects.get(pk=box.session.pk)
    assert current.transcript == [{"role": "user", "content": "replacement turn"}]
    assert current.turn_token is not None and current.in_flight_until is not None


@pytest.mark.heavy
def test_invocation_history_has_a_finite_admission_limit(box):
    PrivateInvocation.objects.bulk_create([
        PrivateInvocation(session=box.session, generation=box.session._turn_token,
                          response_identity=box.response_identity, call_identity=f"prior-{number}",
                          argument_hash="a" * 64, tool="create_private_source", result={})
        for number in range(512)])
    with pytest.raises(work.WorkLimitReached, match="history is full"):
        create(box)
    assert not WorkRevision.objects.exists()


def test_cross_chat_and_actor_reads_do_not_disclose_private_source(box, viewer):
    saved = create(box)
    for override in ({"actor": viewer}, {"session": AssistantSession.objects.create(
            studio=box.studio, org=box.studio.org, user=box.actor)}):
        with pytest.raises(PermissionDenied):
            work.read_revision(saved["work_id"], saved["revision_id"], **(ctx(box) | override))


def test_selected_report_toolbox_excludes_all_private_operations(studio_tree, selected_viewer, report_row):
    session = AssistantSession.objects.create(studio=studio_tree, org=studio_tree.org,
        user=selected_viewer, scope="report", report=report_row)
    assert turns.claim(session, 300)
    box = AssistantToolbox(studio_tree, actor=selected_viewer, session=session, scope="report", report=report_row)
    assert tools.AUTHORING_NAMES.isdisjoint(s["name"] for s in box.schemas)
    assert box.execute("list_private_work", {}).startswith("Error")


def test_legacy_work_after_retention_cannot_reenter_model_context(box):
    saved = create(box)
    AssistantSession.objects.filter(pk=box.session.pk).update(authoring_context=None, state=default_state())
    access.remember(box)
    assert "earlier context" in box.execute("read_private_revision", {
        "work_id": saved["work_id"], "revision_id": saved["revision_id"]})
    # Existing owner source delivery has its independent original lineage gate.
    assert work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box))["files"] == FILES


def test_unrepresentable_context_still_checks_its_known_dependencies(box, report_row):
    from apps.assistant.source_tools import check_history
    access.reports_disclosed(box, [report_row.slug])
    access.remember(box, blocked="Private authoring cannot represent historical alert context.")
    Report.objects.filter(pk=report_row.pk).update(present_in_scan=False)
    with pytest.raises(PermissionDenied):
        check_history(box.session, actor=box.actor, studio=box.studio)


def test_starter_keeps_snapshot_and_percent_units_inside_tool_reply(box):
    guidance = json.loads(box.execute("private_source_guidance", {"topic": "report-starter"}))["guidance"]
    assert len(guidance) <= 32000
    assert "0.125 displays 12.50%" in guidance
    assert "divide by 100 once" in guidance
    assert "WITHOUT dataset_id" in guidance and "WITH dataset_id" in guidance
    assert "agg='ratio'" in guidance and "snapshots/<query UUID>.json" in guidance
    assert "DataSource(id=" in guidance and "KpiRow(kpis=" in guidance


def test_preview_guidance_is_fixed_package_resource(box):
    result = json.loads(box.execute("private_source_guidance", {"topic": "private-preview"}))
    assert "export_preview(ctx)" in result["guidance"]
    from trellum import __version__
    from trellum.validation.private_preview import VERSION
    assert result["package_version"] == __version__ and result["private_preview_version"] == VERSION
    assert "Saving does not execute" in result["compatibility"]


@pytest.mark.heavy
def test_provider_chunk_count_does_not_multiply_lease_queries(box, monkeypatch):
    def adapter(*args, **kwargs):
        for _ in range(100):
            yield {"type": "text_delta", "text": "draft"}
        yield {"type": "response", "blocks": [{"type": "text", "text": "draft"}], "stop_reason": "end_turn",
               "usage": {"input_tokens": 1, "output_tokens": 1}}
    monkeypatch.setattr(llm, "_adapter", lambda provider: adapter)
    with CaptureQueriesContext(connection) as queries:
        list(llm.stream_turn(llm.LLMConfig(provider="anthropic", api_key="synthetic"), box.session.state,
             "Explain", toolbox=box, system_blocks=[], max_turns=1))
    checks = [q for q in queries if q["sql"].startswith("SELECT 1 AS") and '"turn_token"' in q["sql"]]
    assert 3 <= len(checks) <= 10


@pytest.mark.heavy
def test_view_progress_queries_depend_on_elapsed_time_not_chunk_count(box, login, monkeypatch):
    from types import SimpleNamespace
    from apps.assistant import chat_turn
    clock = [100.0]
    monkeypatch.setattr(chat_turn, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    counts = []
    client = login(box.actor)
    url = f"/s/{box.studio.org.slug}/{box.studio.slug}/api/assistant/sessions/{box.session.pk}/message"
    turns.release(box.session)
    for chunks in (10, 1000):
        def stream(*args, **kwargs):
            # Capture the connection that consumes the stream and checks the lease.
            with CaptureQueriesContext(connection) as queries:
                for _ in range(chunks):
                    yield {"type": "text_delta", "text": "x"}
                    yield {"type": "keepalive"}
                clock[0] += 2
                yield {"type": "keepalive"}
                yield {"type": "done"}
            counts.append(sum(q["sql"].startswith("SELECT 1 AS") and '"turn_token"' in q["sql"] for q in queries))
        monkeypatch.setattr(llm, "stream_turn", stream)
        events = frames(client.post(url, data=json.dumps({"message": "Explain"}), content_type="application/json"))
        assert sum(len(data["text"]) for name, data in events if name == "text_delta") == chunks
    assert counts == [2, 2]  # One elapsed-time check and one delivery check per turn.


@pytest.mark.heavy
def test_hundreds_of_catalog_reports_allow_private_authoring_and_bulk_revocation(box):
    counts = []
    for size in (20, 300):
        Report.objects.bulk_create([Report(studio=box.studio, slug=f"catalog-{n}", name=f"Catalog {n}")
                                    for n in range(20 if size == 300 else 0, size)])
        box._reports = None
        box._authoring_inventory_recorded = False
        box.reports()
        box.call_identity = uuid.uuid4().hex
        saved = create(box)
        assert len(WorkRevision.objects.get(pk=saved["revision_id"]).provenance) >= size
        with CaptureQueriesContext(connection) as queries:
            assert work.list_work(**ctx(box)).object_list
            assert overview(**ctx(box)).object_list
        counts.append(len(queries))
    assert counts[0] == counts[1]
    assert counts[1] <= 30
    Report.objects.filter(studio=box.studio, slug="catalog-299").update(present_in_scan=False)
    for read in (lambda: work.read_revision(saved["work_id"], saved["revision_id"], **ctx(box)),
                 lambda: work.list_work(**ctx(box)), lambda: overview(**ctx(box))):
        with pytest.raises(PermissionDenied):
            read()


def test_denied_report_source_read_does_not_poison_ordinary_chat(box, report_row):
    from apps.assistant.source_tools import check_history
    directory = box.studio.project_root / "reports" / report_row.slug
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "queries.py").write_text("# private report source\n")
    box.share_report_source = False
    OrgAssistantConfig.objects.filter(org=box.studio.org).update(share_report_source=False)
    assert box.execute("read_doc", {"path": f"reports/{report_row.slug}/queries.py"}).startswith("Error")
    assert not any(p["id"].startswith("report-source:") for p in box.session.authoring_context["pins"])
    check_history(box.session, actor=box.actor, studio=box.studio)


ANALYSIS_FILES = [{"path": "analysis.py", "content": "# Source is stored, never run on the host.\n"},
                  {"path": "helpers/math.py", "content": "def calculate(value): return value\n"}]


def test_analysis_authoring_identity_kind_and_report_navigation(box):
    saved = create(box, ANALYSIS_FILES)
    assert create(box, list(reversed(ANALYSIS_FILES))) == saved
    revision = WorkRevision.objects.get(pk=saved['revision_id'])
    assert revision.source_kind == 'analysis'
    outputs = list(overview(**ctx(box)))
    assert len(outputs) == 1 and outputs[0]['output_kind'] == 'analysis'
    assert outputs[0]['preparation'] is None and outputs[0]['result_url'] is None
    revised = edit(box, saved, ANALYSIS_FILES)
    assert WorkRevision.objects.get(pk=revised['revision_id']).source_kind == 'analysis'
    assert work.read_revision(saved['work_id'], revised['revision_id'], **ctx(box))['files'] == ANALYSIS_FILES
    with pytest.raises(work.WorkError, match='separate private work'):
        edit(box, revised, FILES)
    from apps.assistant.models import AgentRun, AgentExecutionReservation
    assert not AgentRun.objects.exists() and not AgentExecutionReservation.objects.exists()


@pytest.mark.parametrize('files', [
    ANALYSIS_FILES + FILES,
    ANALYSIS_FILES + [{'path': 'report.yaml', 'content': 'kind: report'}],
    ANALYSIS_FILES + [{'path': 'snapshots/input.py', 'content': ''}],
    ANALYSIS_FILES + [{'path': 'Snapshots/input.py', 'content': ''}],
    ANALYSIS_FILES + [{'path': 'requirements.txt', 'content': ''}],
    [{'path': 'nested/analysis.py', 'content': ''}],
])
def test_analysis_rejects_mixed_reserved_and_installation_inputs(box, files):
    with pytest.raises(work.WorkError):
        create(box, files)
    assert not PrivateInvocation.objects.exists() and not WorkRevision.objects.exists()


@pytest.mark.parametrize('topic', ['analysis-results', 'snapshots'])
def test_fixed_analysis_guidance(box, topic):
    payload = json.loads(box.execute('private_source_guidance', {'topic': topic}))
    assert payload['topic'] == topic and 'analysis' in payload['guidance'].lower()


def test_untrusted_selected_query_does_not_create_revision(box):
    with pytest.raises(PermissionDenied):
        tools.mutate(box, 'create_private_source', {'files': ANALYSIS_FILES, 'source_query_ids': [str(uuid.uuid4())]})
    assert not WorkRevision.objects.exists() and not PrivateInvocation.objects.exists()


@pytest.mark.parametrize('change', ['none', 'cross_chat', 'failed', 'revoked', 'bytes', 'count'])
def test_selected_queries_resolve_authority_and_cumulative_bounds(source_context, assistant_config, change):
    from apps.assistant.models import SourceQuery
    studio, user, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, user, session)
    # Synthetic stored observations; no source connection or generated execution.
    other = AssistantSession.objects.create(studio=studio, org=studio.org, user=user) if change == 'cross_chat' else None
    queries = [SourceQuery.objects.create(studio=studio, org=studio.org, user=user,
        session=other if change == 'cross_chat' and n == 0 else session,
        grant=grant, state='succeeded', kind='query', sql="SELECT 1 FROM analytics.sales", policy_fingerprint=policy_fingerprint(grant),
        result={'columns': ['value'], 'rows': [[n]], 'truncated': False, 'elapsed_ms': 1, 'query': 'SELECT 1', 'executed_at': timezone.now().isoformat()}) for n in range(17 if change == 'count' else 2)]
    if change == 'failed':
        SourceQuery.objects.filter(pk=queries[0].pk).update(state='failed')
    elif change == 'revoked':
        grant.users.clear()
    elif change == 'bytes':
        from django.db.models import QuerySet
        QuerySet.update(SourceQuery.objects.filter(pk=queries[0].pk), result={'text': 'x' * 262144})
    if change in ('cross_chat', 'failed', 'revoked', 'bytes'):
        with pytest.raises((PermissionDenied, work.WorkError)):
            tools.mutate(box, 'create_private_source', {'files': ANALYSIS_FILES, 'source_query_ids': [str(queries[0].pk)]})
        assert not WorkRevision.objects.exists() and not PrivateInvocation.objects.exists()
        return
    access.remember(box, [{'id': str(q.pk), 'policy': q.policy_fingerprint} for q in queries[1:]])
    args = {'files': ANALYSIS_FILES, 'source_query_ids': [str(queries[0].pk)]}
    saved = tools.mutate(box, 'create_private_source', args)
    assert tools.mutate(box, 'create_private_source', args) == saved
    row = WorkRevision.objects.get(pk=saved['revision_id'])
    assert row.provenance == access.merge([{'id': str(q.pk), 'policy': q.policy_fingerprint} for q in queries])
    box.call_identity = 'explicit-source-only-edit'
    edited = tools.mutate(box, 'append_private_source', {'work_id': saved['work_id'], 'expected_revision': saved['revision_id'], 'files': ANALYSIS_FILES, 'source_query_ids': []})
    assert WorkRevision.objects.get(pk=edited['revision_id']).provenance == row.provenance
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        work.read_revision(saved['work_id'], edited['revision_id'], **ctx(box))


def test_execution_tool_is_default_unavailable_without_admission(box, monkeypatch, settings):
    from apps.assistant import agent_runs, analysis_controller, private_runtime
    from apps.assistant.models import AgentRun, AgentExecutionReservation
    saved = create(box, ANALYSIS_FILES)
    def forbidden(*args, **kwargs):
        pytest.fail('Unavailable execution must not admit, reserve or dispatch')
    monkeypatch.setattr(agent_runs, 'admit_run', forbidden)
    monkeypatch.setattr(analysis_controller.AnalysisController, 'run_once', forbidden)
    monkeypatch.undo()
    monkeypatch.setattr(agent_runs, 'admit_run', forbidden)
    monkeypatch.setattr(analysis_controller.AnalysisController, 'run_once', forbidden)
    settings.TRELLUM_ANALYSIS_ENABLED = True
    assert private_runtime.get_runtime() is None
    args = {'work_id': saved['work_id'], 'revision_id': saved['revision_id'], 'kind': 'analysis'}
    first = json.loads(box.execute('run_private_source', args))
    assert first == json.loads(box.execute('run_private_source', args))
    assert first['status'] == 'analysis_unavailable' and not first['accepted'] and not first['executed']
    assert not AgentRun.objects.exists() and not AgentExecutionReservation.objects.exists()
    assert PrivateInvocation.objects.count() == 1  # only the source save
    assert box.execute('run_private_source', {**args, 'enabled': True}).startswith('Error')
    assert box.execute('run_private_source', {**args, 'kind': 'report'}).startswith('Error')
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: object())
    revised = edit(box, saved, ANALYSIS_FILES)
    assert revised['revision_id'] != saved['revision_id']
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: None)
    assert box.execute('run_private_source', args).startswith('Error')


def test_disabled_private_runtime_refuses_python_drafts_hides_tools_but_allows_analysis_documents(
    box, monkeypatch, settings,
):
    from apps.assistant import private_runtime

    settings.TRELLUM_ANALYSIS_ENABLED = False
    monkeypatch.setattr(private_runtime, 'get_runtime', lambda: None)

    offered = {s['name']: s for s in box.schemas}
    assert tools.PYTHON_EXECUTION_TOOLS.isdisjoint(offered)
    assert 'create_private_source' in offered
    assert 'kind: analysis' in offered['create_private_source']['description']

    # Attempting to save a Python report or analysis.py is refused and creates no draft.
    err_report = box.execute('create_private_source', {'files': FILES})
    assert err_report.startswith('Error:') and 'TRELLUM_ANALYSIS_ENABLED' in err_report
    err_analysis = box.execute('create_private_source', {'files': ANALYSIS_FILES})
    assert err_analysis.startswith('Error:') and 'TRELLUM_ANALYSIS_ENABLED' in err_analysis
    assert not PrivateWork.objects.exists() and not WorkRevision.objects.exists()

    # Analysis documents (kind: analysis) do not need Python execution and still succeed.
    doc_files = [
        {'path': 'reports/q4-notes/report.yaml', 'content': 'kind: analysis\nslug: q4-notes\nname: Q4 Notes\nformat: article\n'},
        {'path': 'reports/q4-notes/content.md', 'content': '# Q4 Summary\n\nRevenue grew steadily.\n'},
    ]
    saved_doc = json.loads(box.execute('create_private_source', {'files': doc_files}))
    assert saved_doc['status'] == 'saved_privately'
    assert saved_doc['source_kind'] == 'analysis_document'
    assert PrivateWork.objects.count() == 1


def test_analysis_source_refuses_report_preparation_even_with_report_kind(box):
    from apps.assistant import private_preview as previews
    from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
    from apps.assistant.preview_models import PreviewPreparation, PreviewReservation
    saved = create(box, ANALYSIS_FILES)
    revision = WorkRevision.objects.get(pk=saved['revision_id'])
    candidate = synthetic_candidate(ctx(box), revision=revision)[2]
    # Test-only inconsistent kind is not a renderer admission authority.
    with pytest.raises(PermissionDenied):
        previews._candidate(candidate.pk, **ctx(box))
    assert not PreviewPreparation.objects.exists() and not PreviewReservation.objects.exists()


def test_recipe_disclosure_records_full_pins_and_allows_later_authoring(source_context, assistant_config):
    from apps.assistant.tests.test_private_work import succeeded_query, expire_query_result
    studio, actor, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, actor, session)
    query = succeeded_query(ctx(box), grant)
    source, revision = work.create_work(files=ANALYSIS_FILES, source_query_ids=[query.pk], **ctx(box))
    expire_query_result(query)
    payload = json.loads(box.execute('read_private_recipes', {'work_id': str(source.pk), 'revision_id': str(revision.pk)}))
    assert payload['recipes'][0]['sql']
    assert access.inherited(box) == revision.provenance
    args = {'work_id': str(source.pk), 'expected_revision': str(revision.pk), 'files': ANALYSIS_FILES, 'source_query_ids': []}
    saved = tools.mutate(box, 'append_private_source', args)
    assert saved['snapshot_query_ids'] == []
    assert WorkRevision.objects.get(pk=saved['revision_id']).provenance == revision.provenance
    # [] and omission are different invocation arguments, even when source matches.
    with pytest.raises(work.WorkError, match='different arguments'):
        tools.mutate(box, 'append_private_source', {k: v for k, v in args.items() if k != 'source_query_ids'})
    grant.users.clear()
    assert box.execute('read_private_recipes', {'work_id': str(source.pk), 'revision_id': str(revision.pk)}).startswith('Error:')


def test_selected_snapshot_cumulative_bytes_are_bounded(source_context, assistant_config):
    from apps.assistant import storage
    from apps.assistant.tests.test_private_work import succeeded_query
    studio, actor, session, grant = source_context
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, actor, session)
    queries = []
    for _ in range(5):
        queries.append(succeeded_query(ctx(box), grant, rows=[['x' * (1800 * 1024)]]))
        storage.release(session)
    with pytest.raises(work.WorkError, match='8 MiB'):
        tools.mutate(box, 'create_private_source', {'files': ANALYSIS_FILES, 'source_query_ids': [str(q.pk) for q in queries]})
    assert not WorkRevision.objects.exists() and not PrivateInvocation.objects.exists()


@pytest.mark.parametrize("compare", [False, True])
def test_save_private_sql_table_uses_only_bound_durable_snapshot(source_context, assistant_config, settings, tmp_path, monkeypatch, compare):
    from apps.assistant import answer_review, source_queries, source_tools, table_reports
    from apps.assistant.models import SourceQuery
    from apps.assistant.query_recipes import snapshot_bytes
    from apps.assistant.tests.test_private_work import expire_query_result

    studio, user, session, grant = source_context
    settings.TRELLUM_GROUNDED_CHAT_ORGS = [str(studio.org_id)]
    OrgAssistantConfig.objects.filter(pk=assistant_config.pk).update(actions_enabled=True)
    box = make_box(studio, user, session)
    sql = "SELECT total FROM analytics.sales"
    args = {"source_id": grant.pk, "sql": sql}
    columns, rows = ["total"], [["17585.63"]]
    if compare:
        from apps.assistant.source_periods import comparison_sql, COMPARISON_COLUMNS
        from trellum.data.assistant_query import validate_query
        args = dict(source_id=grant.pk, relation="analytics.sales", date_column="day", value_column="net_sales_usd", days=7)
        sql = validate_query(comparison_sql(args), grant.relations)
        columns = list(COMPARISON_COLUMNS)
        rows = [["2026-11-21", "2026-11-27", "52675.00", "2026-11-28", "2026-12-04", "52451.00", "-224.00", "-0.43"]]
    job = SourceQuery.objects.create(studio=studio, org=studio.org, user=user, session=session, grant=grant,
        state="succeeded", kind="query", sql=sql, finished_at=timezone.now(), policy_fingerprint=policy_fingerprint(grant), result={
            "columns": columns, "rows": rows, "truncated": False, "elapsed_ms": 1,
            "query": sql, "executed_at": timezone.now().isoformat()})
    payload = source_queries.public_result(job, **ctx(box))
    entry = {"role": "tool", "name": "compare_source_periods" if compare else "query_source", "tool_use_id": "read-answered",
             "input": args, "provenance": source_tools.evidence(job, payload)}
    ref = answer_review.reference(entry)
    identity = {k: ref[k] for k in ("tool_result_id", "evidence_hash")}
    table = {"role": "assistant", "_answer_evidence": [identity], "_answer_table_columns": columns}
    session.state["transcript"] = [entry, table]
    saved = tools.mutate(box, table_reports.NAME, {})
    rev = WorkRevision.objects.get(pk=saved["revision_id"])
    assert rev.snapshot_query_ids == [str(job.pk)]
    assert {"id": str(job.pk), "policy": job.policy_fingerprint} in rev.provenance
    loader = next(f["content"] for f in rev.content if f["path"] == table_reports.INPUT)
    assert "17585.63" not in str(rev.content) and sql not in str(rev.content)
    monkeypatch.setenv("TRELLUM_SNAPSHOTS_DIR", str(tmp_path))
    (tmp_path / f"{job.pk}.json").write_bytes(snapshot_bytes(job.result))
    namespace = {}
    exec(compile(loader, "result_input.py", "exec"), namespace)
    loaded = namespace["load_snapshot"]()
    if compare:
        assert loaded["table"] == {"columns": ["Period", "From", "Through", "Net sales USD"],
                                   "data": [["Current", "2026-11-28", "2026-12-04", "52451.00"],
                                            ["Previous", "2026-11-21", "2026-11-27", "52675.00"]]}
        assert "-224.00 (-0.43%)" in loaded["source"]
        assert "52451" not in loader and "2026-11-28" not in loader
    else:
        assert loaded["table"] == {"columns": ["total"], "data": [["17585.63"]]}
    with pytest.raises(work.WorkError, match="cannot be published"):
        table_reports.private_only(rev)
    with pytest.raises(work.WorkError):
        tools.mutate(box, table_reports.NAME, {"tool_result_id": str(job.pk), "evidence_hash": identity["evidence_hash"]})
    table["_answer_evidence"] = [identity, identity]
    with pytest.raises(work.WorkError):
        tools.mutate(box, table_reports.NAME, {})
    table["_answer_evidence"] = [identity]
    changed = edit(box, saved, FILES)
    with pytest.raises(work.WorkError, match="cannot be published"):
        table_reports.private_only(WorkRevision.objects.get(pk=changed["revision_id"]))
    grant.users.clear()
    with pytest.raises(PermissionDenied):
        tools.mutate(box, table_reports.NAME, {})
    grant.users.add(user)
    expire_query_result(job)
    with pytest.raises(PermissionDenied):
        tools.mutate(box, table_reports.NAME, {})


@pytest.mark.parametrize("message", ["Make a copy of this report", "Copy this report", "Duplicate this report"])
def test_explicit_selected_report_copy_clears_edit_guard(box, message):
    from apps.assistant import context_refs, source_tools
    saved = create(box)
    choice, = context_refs.choices(kind="work", query=saved["work_id"], **ctx(box))["results"]
    args = {"source_work_id": saved["work_id"], "expected_source_revision": saved["revision_id"],
            "title": "Separate copy"}
    box.private_edit_work_id = saved["work_id"]
    box.call_identity = "unrequested-copy"
    assert "selected private report" in box.execute(tools.COPY_REPORT, args)
    assert PrivateWork.objects.count() == 1
    source_tools.workspace_route(box, message, [choice], active_report=choice)
    assert box.private_edit_work_id is None
    box.call_identity = "requested-copy"
    copied = json.loads(box.execute(tools.COPY_REPORT, args))
    assert copied["work_id"] != saved["work_id"]
    assert PrivateWork.objects.count() == WorkRevision.objects.count() == 2


def test_private_edit_tracks_saved_draft_without_run_and_never_claims_read_only(box):
    from apps.assistant import source_tools, system_prompt

    saved = create(box)
    assert box.private_draft == {
        "work": saved["work_id"],
        "revision": saved["revision_id"],
        "kind": "report",
    }

    # Even with no run_private_source result (e.g. execution unavailable/failed),
    # a single saved report draft in the session is targeted for follow-up edits.
    source_tools.workspace_route(box, 'Change only the bar chart title to "Gross sales by trading date".', [])
    assert box.private_edit_work_id == saved["work_id"]
    assert not box.private_edit_needs_target
    offered = {item["name"]: item["input_schema"] for item in box.schemas}
    assert "edit_private_report" in offered
    assert offered["edit_private_report"]["properties"]["work_id"]["enum"] == [saved["work_id"]]
    assert tools.followup_context(box)["most_recent_report_draft"]["work_id"] == saved["work_id"]

    # With two drafts in the session, a recent private_draft entry in the previous
    # turn uniquely targets the newly saved draft even when run_private_source failed.
    box.private_edit_work_id = None
    box.session.state["_private_edit_work_id"] = None
    box.call_identity = "second-unsent-run"
    second = create(box)
    box.session.state["transcript"] = [
        {"role": "user", "content": "Build a new private report titled Finance close"},
        {"role": "tool", "name": "create_private_source", "private_draft": {
            "work": second["work_id"], "revision": second["revision_id"], "kind": "report",
        }},
    ]
    source_tools.workspace_route(box, 'Change only the bar chart title to "Recorded net by date".', [])
    assert box.private_edit_work_id == second["work_id"]
    assert not box.private_edit_needs_target

    # When multiple drafts exist and none is uniquely selected, prompt asks the
    # user to pick a draft and never switches to the read-only header.
    box.session.state["transcript"] = []
    box.session.state["_private_edit_work_id"] = None
    source_tools.workspace_route(box, 'Change only the bar chart title to "Ambiguous title".', [])
    assert box.private_edit_needs_target and box.private_edit_work_id is None
    prompt_text = "\n".join(block["text"] for block in system_prompt.build_system_prompt(box))
    assert "You are STRICTLY read-only" not in prompt_text
    assert "never claim you are read-only" in prompt_text
