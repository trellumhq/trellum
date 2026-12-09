"""Chromium on Django/PostgreSQL with synthetic model responses and report data."""
import pytest
from playwright.sync_api import expect

from apps.assistant import answer_review, context_refs, llm, private_preview, work
from apps.assistant.models import PrivateWork, PublicationOperation, WorkRevision
from apps.assistant.tests.private_preview_fixtures import synthetic_candidate
from apps.assistant.tests.test_answer_review import submission
from apps.assistant.tests.test_conversation_tree_browser import choose, prepare_reports
from apps.assistant.tests.test_message_sse import FakeResponse, ToolUseBlock, fake_llm  # noqa: F401
from apps.assistant.tests.test_private_authoring import FILES
from apps.assistant.tests.test_provider_runtime import response, tool
from apps.assistant.tests.test_tools import built  # noqa: F401
from apps.assistant.tests.test_workspace_browser import (  # noqa: F401
    REAL_STREAM, author_workspace_browser, fast_renderer, installed_package, trusted_install, workspace_browser,
)
from apps.core import roles
from apps.orgs.models import OrgAssistantConfig
from apps.studios.models import StudioMembership

pytestmark = pytest.mark.django_db(transaction=True)


def prepare_source_reports(chat, *titles):
    context = dict(studio=chat.studio, actor=chat.user, session=chat)
    reports = []
    for title in titles:
        item, rev = work.create_work(files=FILES, **context)
        _, _, candidate = synthetic_candidate(context, revision=rev, title=title)
        private_preview.admit(candidate.pk, idempotency_key=str(item.pk), **context)
        assert private_preview.run_once()
        reports.append((item, rev))
    return context, reports


@pytest.mark.parametrize("viewport", [
    pytest.param({"width": 1600, "height": 900}, id="desktop"),
    pytest.param({"width": 390, "height": 844}, id="mobile", marks=pytest.mark.heavy),
])
def test_viewer_report_request_renders_verified_chart_and_role_explanation(workspace_browser, built, viewport, monkeypatch, tmp_path):
    page, base, old, _, errors = workspace_browser
    access = "Creating, editing, and publishing saved reports requires developer access."
    calls = []

    def adapter(config, messages, system, schemas, **kwargs):
        calls.append(set(s["name"] for s in schemas))
        assert any("saved report authoring and publication require developer access" in block["text"] for block in system)
        if len(calls) == 1:
            yield response([tool(name="query_report_data", id="read-report", args={
                "slug": "player-overview", "dataset_id": "revenue_daily", "group_by": ["date"],
                "metrics": [{"column": "revenue", "agg": "sum"}],
            })])
        elif len(calls) == 2:
            entry = next(row for row in reversed(messages) if row.get("tool_use_id") == "read-report")
            args = submission(entry)
            args["text"] = access + " Revenue for the first day was {{result}}. The chart shows both days."
            args["claims"][0].update(column="revenue", expected=150)
            ref = answer_review.reference(entry)
            args["charts"] = [{"type": "bar", "title": "Revenue by date", "x": "date", "y": ["revenue"],
                               **{k: ref[k] for k in ("tool_result_id", "evidence_hash")}}]
            yield response([tool(name="submit_answer", args=args)])
        else:
            pytest.fail("The synthetic report query and chart should finish in two calls")

    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)
    monkeypatch.setattr(llm, "_adapter", lambda provider: adapter)
    page.set_viewport_size(viewport)
    page.goto(base + "/chat")
    expect(page.locator(".assistant-empty")).to_contain_text(access)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / "viewer-empty.png"))
    page.locator("#assistantInput").fill("Create and publish a saved report of revenue by date from the Player Overview report")
    page.locator("#assistantSend").click()
    expect(page.locator("#assistantMessages")).to_contain_text(access)
    chart = page.locator(".assistant-inline-chart")
    expect(chart.get_by_role("img", name="Revenue by date")).to_be_visible()
    chart.get_by_text("View data", exact=False).click()
    expect(chart.locator("tbody tr").first).to_contain_text("150")
    expect(chart.locator("tbody tr").last).to_contain_text("200")
    expect(chart.get_by_role("button", name="Build full report")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert len(calls) == 2 and not {"create_private_source", "run_private_source"} & set.union(*calls)
    assert not PrivateWork.objects.exists() and not PublicationOperation.objects.exists()
    assert errors == []


def test_stale_developer_tab_loses_keep_and_publish_but_retains_preview_and_draft(
    author_workspace_browser, fast_renderer,
):
    page, base, old, _, errors = author_workspace_browser
    _, one, _ = prepare_reports(old)
    page.goto(base + f"/chat?conversation={old.pk}&work={one[0].pk}")
    keep = page.get_by_role("button", name="Keep this version")
    review = page.get_by_role("button", name="Review publication")
    expect(keep).to_be_visible()
    expect(review).to_be_visible()
    page.locator("#privateReportChat").click()
    draft = page.locator("#assistantInput")
    draft.fill("A private draft to retain")
    page.locator("#privateOverlayClose").click()

    # Withhold the refresh until the stale UI has received a real write denial.
    page.route("**/assistant/available?*", lambda route: route.abort())
    StudioMembership.objects.filter(user=old.user, studio=old.studio).update(role=roles.VIEWER)
    with page.expect_response(lambda r: r.url.endswith("/keep")) as denied:
        keep.click()
    assert denied.value.status == 403
    expect(page.locator("#privateReportStatus")).to_contain_text("requires developer access")
    expect(keep).to_be_hidden()
    expect(review).to_be_hidden()
    expect(page.frame_locator("#privateReportFrame iframe").locator(".fw-kpi-value")).to_have_text("100")
    page.locator("#privateReportChat").click()
    expect(draft).to_have_value("A private draft to retain")
    one[0].refresh_from_db()
    assert one[0].kept_revision_id is None and errors == []


@pytest.mark.heavy
def test_chart_queue_from_a_sent_while_b_is_open_uses_a_revision(
    author_workspace_browser, fast_renderer, monkeypatch, fake_llm,
):
    page, base, old, _, errors = author_workspace_browser
    OrgAssistantConfig.objects.filter(org=old.org).update(actions_enabled=True)
    _, (one, two) = prepare_source_reports(old, "Synthetic revenue preview", "Synthetic audience preview")
    old.state["transcript"] = [{"role": "assistant", "content": [{"type": "text", "text": "Earlier private answer"}]}]
    old.save(update_fields=["state"])
    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)
    calls = fake_llm(FakeResponse([ToolUseBlock("finish", "submit_answer", {
        "mode": "help", "text": "Review request received for the first report.",
    })], "tool_use"))
    page.goto(base + f"/chat?conversation={old.pk}&work={one[0].pk}")
    native = page.frame_locator("#privateReportFrame iframe")
    expect(native.locator("canvas").first).to_be_visible()
    select = page.locator("#privateReportSelect")
    expect(select).to_be_enabled()
    select.click()
    native.locator("canvas").first.press("Enter")
    expect(page.locator("#privateQueueDraft")).to_be_visible()
    page.locator("#assistantInput").fill("Change the daily chart")
    page.locator("#privateQueueDraft").click()
    expect(page.locator("#privateQueueCount")).to_have_text("1")
    page.locator("#privateOverlayClose").click()
    choose(page, two)
    expect(page.locator('#privateReportFrame iframe[title^="Synthetic audience preview"]')).to_be_visible()
    expect(page.locator("#privateReportFrame iframe")).to_have_count(1)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/message")) as sent:
        page.locator("#privateReportSend").click()
    payload = sent.value.post_data_json
    assert "active_report" not in payload
    assert "Synthetic revenue preview" in payload["message"] and "Synthetic audience preview" not in payload["message"]
    assert [ref["revision"] for ref in payload["context_refs"]] == [str(one[1].pk)]
    expect(page.locator("#assistantMessages")).to_contain_text("Review request received for the first report.")
    offered = {schema["name"]: schema["input_schema"] for schema in calls[0]["tools"]}
    assert offered["append_private_source"]["properties"]["work_id"]["enum"] == [str(one[0].pk)]
    assert WorkRevision.objects.count() == 2 and errors == []


def test_followup_uses_current_report_revision_with_an_older_composer_chip(
    author_workspace_browser, fast_renderer, monkeypatch, fake_llm, report_row,
):
    page, base, old, _, errors = author_workspace_browser
    OrgAssistantConfig.objects.filter(org=old.org).update(actions_enabled=True)
    context, ((item, first),) = prepare_source_reports(old, "Original report")
    old.state["transcript"] = [{"role": "assistant", "content": [{"type": "text", "text": "Earlier private answer"}]}]
    old.authoring_context = {"version": 1, "pins": []}
    old.save(update_fields=["authoring_context", "state"])
    monkeypatch.setattr(llm, "stream_turn", REAL_STREAM)

    def answer(text):
        return FakeResponse([ToolUseBlock("finish", "submit_answer", {"mode": "help", "text": text})], "tool_use")

    updated_files = [dict(file, content=file["content"].replace("name: Example", "name: Updated report")) for file in FILES]
    calls = fake_llm(
        FakeResponse([ToolUseBlock("edit", "append_private_source", {
            "work_id": str(item.pk), "expected_revision": str(first.pk), "files": updated_files,
        })], "tool_use"),
        answer("The report title revision was saved."),
        answer("Follow-up about the updated report."),
    )

    page.goto(base + f"/chat?conversation={old.pk}&work={item.pk}")
    native = page.frame_locator("#privateReportFrame iframe")
    expect(native.locator("canvas").first).to_be_visible()

    # Queue against the first preview, then leave that selection in the queue.
    select = page.locator("#privateReportSelect")
    expect(select).to_be_enabled()
    select.click()
    native.locator("canvas").first.press("Enter")
    queue = page.locator("#privateQueueDraft")
    expect(queue).to_be_visible()
    draft = page.locator("#assistantInput")
    draft.fill("Check the original chart")
    queue.click()
    expect(page.locator("#privateQueueCount")).to_have_text("1")
    page.locator('#assistantContextChips [data-kind="work"]').click()

    def legacy_work_choice(route):
        response = route.fetch()
        body = response.json()
        for row in body["results"]:
            row.pop("work_id", None)
        route.fulfill(response=response, json=body)

    # A cached chip can have only the signed selector, revision and label.
    page.route("**/assistant/context?*kind=work&q=", legacy_work_choice, times=1)
    first_choice, = context_refs.choices(kind="work", query=str(item.pk), **context)["results"]
    other_choice, = context_refs.choices(kind="report", query=report_row.slug, **context)["results"]
    other_ref = {key: other_choice[key] for key in ("kind", "id", "revision")}
    for tab, choice in (("This chat", first_choice), ("Reports", other_choice)):
        page.locator("#assistantAddContext").click()
        page.get_by_role("button", name=tab, exact=True).click()
        page.get_by_role("button", name=choice["label"], exact=True).click()

    def message_post(response):
        return response.request.method == "POST" and response.url.endswith("/message")

    send = page.locator("#assistantSend")
    draft.fill("Update the report title")
    # The synthetic turn saves source only. Hold its overview read until the
    # test has prepared the edited report.
    overview = f"**/sessions/{old.pk}/work?*"
    held_overview = []
    page.route(overview, lambda route: held_overview.append(route), times=1)
    with page.expect_request(overview), page.expect_response(message_post) as edit:
        send.click()
    assert edit.value.ok
    expect(page.locator("#assistantMessages")).to_contain_text("The report title revision was saved.", timeout=15000)
    expect(send).to_have_text("Send")
    old.refresh_from_db()
    second = WorkRevision.objects.filter(work=item, number=2).first()
    assert second is not None, [row["content"] for row in old.state["transcript"] if row["role"] == "tool"]
    assert second.parent_id == first.pk
    assert {r["revision"] for r in old.state["_turn_context_refs"]} == {str(second.pk), other_ref["revision"]}

    _, _, candidate = synthetic_candidate(context, revision=second, title="Updated report")
    preparation = private_preview.admit(candidate.pk, idempotency_key=str(second.pk), **context)
    assert private_preview.run_once()
    preparation.refresh_from_db()
    assert preparation.state == "ready", preparation.message
    page.locator("#privateOverlayClose").click()
    held_overview[0].continue_()
    expect(page.locator(f'#privateWorkList li[data-work="{item.pk}"] .assistant-work-open')).to_have_attribute(
        "title", "Updated report",
    )
    choose(page, (item, second))
    expect(page.locator('#privateReportFrame iframe[title^="Updated report"]')).to_be_visible()
    expect(page.locator("#privateReportChat")).to_be_enabled()
    if not draft.is_visible():
        page.locator("#privateReportChat").click()

    draft.fill("Explain the updated report")
    expect(page.locator("#assistantContextChips button")).to_have_count(2)
    with page.expect_response(message_post) as followup:
        send.click()
    assert followup.value.ok, followup.value.text()
    payload = followup.value.request.post_data_json
    assert payload["active_report"] == {"kind": "work", "id": first_choice["id"], "revision": str(second.pk)}
    assert payload["context_refs"] == [other_ref]
    expect(page.locator("#assistantMessages")).to_contain_text("Follow-up about the updated report.", timeout=15000)
    expect(send).to_have_text("Send")
    assert len(calls) == 3

    page.locator("#privateOverlayClose").click()
    with page.expect_response(message_post) as denied:
        page.locator("#privateReportSend").click()
    assert denied.value.status == 403
    payload = denied.value.request.post_data_json
    assert "active_report" not in payload
    assert "Original report" in payload["message"] and "Check the original chart" in payload["message"]
    assert {"kind": "work", "id": first_choice["id"], "revision": str(first.pk)} in payload["context_refs"]
    assert other_ref in payload["context_refs"]
    assert len(calls) == 3 and errors == []


def test_report_revoked_after_lookup_preserves_composer_draft(author_workspace_browser, fast_renderer):
    page, base, old, turns, errors = author_workspace_browser
    context, (one,) = prepare_source_reports(old, "Synthetic revenue preview")
    page.goto(base + f"/chat?conversation={old.pk}&work={one[0].pk}")
    expect(page.frame_locator("#privateReportFrame iframe").locator(".fw-kpi-value")).to_have_text("100")
    expect(page.locator("#privateReportChat")).to_be_enabled()
    page.locator("#privateReportChat").click()
    draft = page.locator("#assistantInput")
    draft.fill("Add a new regional chart to this report")

    held = []
    page.route("**/message", lambda route: held.append(route), times=1)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/message")) as sent:
        page.locator("#assistantSend").click()
    expect(page.locator("#assistantSend")).to_have_text("Stop")
    assert len(held) == 1
    assert sent.value.post_data_json["active_report"]["revision"] == str(one[1].pk)
    work.discard_work(one[0].pk, **context)
    with page.expect_response(lambda r: r.url.endswith("/message")) as denied:
        held[0].continue_()
    assert denied.value.status == 403 and denied.value.json()["code"] == "active_report_changed"
    expect(draft).to_have_value("Add a new regional chart to this report")
    expect(page.locator("#assistantSystemStatus")).to_contain_text("unavailable or changed")
    assert turns == [] and errors == []


@pytest.mark.parametrize('denied', [False, pytest.param(True, marks=pytest.mark.heavy)])
def test_clarification_answer_uses_visible_report_and_retains_rejected_draft(
    author_workspace_browser, fast_renderer, monkeypatch, fake_llm, denied,
):
    page, base, old, _, errors = author_workspace_browser
    OrgAssistantConfig.objects.filter(org=old.org).update(actions_enabled=True)
    _, (one, two) = prepare_source_reports(old, 'First report', 'Second report')
    old.state['transcript'] = [{'role': 'assistant', 'content': [{'type': 'text', 'text': 'Which orientation?'}],
        'clarification': {'fields': ['chart'], 'questions': [{'id': 'orientation', 'question': 'Which orientation?',
            'options': [{'label': 'Horizontal'}, {'label': 'Vertical'}]}]}}]
    old.save(update_fields=['state'])
    monkeypatch.setattr(llm, 'stream_turn', REAL_STREAM)
    calls = fake_llm(FakeResponse([ToolUseBlock('finish', 'submit_answer', {
        'mode': 'help', 'text': 'The second report is selected.',
    })], 'tool_use'))
    page.goto(base + f'/chat?conversation={old.pk}&work={one[0].pk}')
    expect(page.locator('#privateReportFrame iframe[title^="First report"]')).to_be_visible()
    choose(page, two)
    expect(page.locator('#privateReportFrame iframe[title^="Second report"]')).to_be_visible()
    page.locator('#privateReportChat').click()
    dock = page.locator('#assistantClarify')
    expect(dock).to_be_visible()
    draft = page.locator('#assistantInput')
    sent = []
    page.on('request', lambda request: sent.append(request) if request.method == 'POST' and request.url.endswith('/message') else None)
    if denied:
        draft.fill('Horizontal, with labels')
        page.route('**/assistant/context?*', lambda route: route.fulfill(status=403, json={}), times=1)
        page.locator('#assistantSend').click()
        expect(page.locator('#assistantSystemStatus')).to_contain_text('context is unavailable')
        expect(draft).to_have_value('Horizontal, with labels')
        expect(dock).to_be_visible()
        assert sent == [] and calls == []
    else:
        dock.get_by_role('radio', name='A Horizontal').click()
        with page.expect_request(lambda request: request.method == 'POST' and request.url.endswith('/message')) as request:
            page.locator('#assistantSend').click()
        body = request.value.post_data_json
        assert body['message'] == 'Horizontal'
        assert body['active_report']['revision'] == str(two[1].pk)
        expect(page.locator('#assistantMessages')).to_contain_text('The second report is selected.')
        schema = next(row['input_schema'] for row in calls[0]['tools'] if row['name'] == 'append_private_source')
        assert schema['properties']['work_id']['enum'] == [str(two[0].pk)]
    assert WorkRevision.objects.count() == 2 and errors == []
